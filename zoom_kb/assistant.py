"""Digests and fact cards for the work assistant, built from confirmed channels.

Extraction runs after a sync, never because the assistant reads the API. Every
published object keeps its ID for life; objects that stop applying become tombstones.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Literal
from urllib.parse import quote as url_quote

from pydantic import BaseModel, Field

from .ai_topics import OpenAISettings, TopicAIService
from .config import ASSISTANT_PROMPT_VERSION, ASSISTANT_SEGMENT_GAP_HOURS
from .db import Database
from .redaction import REDACTION_LEVEL, Redactor, generalize
from .sync import SyncService, parse_zoom_time
from .token_store import TokenStore


SOURCE = "zoom_chat"
SCHEMA_VERSION = "1.2"
ITEM_TYPES = ("decision", "risk", "blocker", "progress", "customer_request", "action_item", "question")
MIN_BACKFILL_DAYS = 31  # 30 days promised to the client, plus its look-back.
MAX_QUOTE_CHARS = 200
UNQUOTED_MAX_CONFIDENCE = 0.5
SEGMENT_MAX_MESSAGES = 120
SEGMENT_MAX_CHARS = 40000
EXTRACTION_WORKERS = 4
EXPORT_DAYS = 30
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "assistant_digest.md"


class RawTags(BaseModel):
    products: list[str]
    versions: list[str]
    features: list[str]


class ExtractedItem(BaseModel):
    type: Literal["decision", "risk", "blocker", "progress", "customer_request", "action_item", "question"]
    title: str
    summary: str
    status: Literal["open", "resolved", "unknown"]
    raw_tags: RawTags
    owner: str | None
    raised_by: str | None
    customer: str | None
    date_mentioned: str | None
    quote: str | None
    quote_ref: str
    confidence: float = Field(ge=0, le=1)


class ExtractedDigest(BaseModel):
    subject: str
    summary: str
    key_points: list[str]
    decisions: list[str]
    open_questions: list[str]
    action_items: list[str]
    raw_tags: RawTags
    importance: Literal["high", "medium", "low"]
    message_refs: list[str]
    items: list[ExtractedItem]


class DigestExtraction(BaseModel):
    topics: list[ExtractedDigest]


class AssistantConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class AssistantConfig:
    version: str
    channel_ids: tuple[str, ...]
    internal_domains: frozenset[str]
    backfill_days: int
    deletion_recheck_days: int
    message_link_template: str


def load_assistant_config(path: Path) -> AssistantConfig:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as error:
        raise AssistantConfigError("The assistant channel list has not been set up.") from error
    except (OSError, ValueError) as error:
        raise AssistantConfigError("The assistant configuration file is not valid JSON.") from error
    try:
        config = AssistantConfig(
            version=str(payload["version"]),
            channel_ids=tuple(dict.fromkeys(str(channel["id"]) for channel in payload["channels"])),
            internal_domains=frozenset(str(domain).strip().lower() for domain in payload["internal_domains"]),
            backfill_days=int(payload["backfill_days"]),
            deletion_recheck_days=int(payload["deletion_recheck_days"]),
            message_link_template=str(payload["message_link_template"]),
        )
        config.message_link_template.format(channel_id="", message_id="")
    except (KeyError, TypeError, ValueError, IndexError) as error:
        raise AssistantConfigError(f"The assistant configuration is incomplete or invalid: {error}") from error
    if config.backfill_days < MIN_BACKFILL_DAYS:
        raise AssistantConfigError(f"backfill_days must be at least {MIN_BACKFILL_DAYS}.")
    if config.deletion_recheck_days < 1 or not config.internal_domains:
        raise AssistantConfigError("deletion_recheck_days and internal_domains must not be empty.")
    return config


def iso_micro(value: datetime) -> str:
    """Fixed-width UTC timestamp, so that text order is time order."""
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def canonical_hash(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def stable_id(prefix: str, *parts: str) -> str:
    return f"{prefix}_" + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:24]


def build_manifest(
    *, run_id: str, since: str | None, until: str | None, content: Any,
    digests: int = 0, items: int = 0, tombstones: int = 0,
) -> dict[str, Any]:
    return {
        "source": SOURCE,
        "run_id": run_id,
        "schema_version": SCHEMA_VERSION,
        "vocab_hint_version": None,
        "generated_at": iso_micro(utc_now()),
        "window": {"since": since, "until": until, "semantics": "[since,until)"},
        "counts": {"digests": digests, "items": items, "tombstones": tombstones},
        "content_hash": canonical_hash(content),
    }


# --- Checks against the original wording -------------------------------------------

_QUOTE_VARIANTS = {"'": "['’‘]", "’": "['’‘]", "‘": "['’‘]", '"': '["“”]', "“": '["“”]', "”": '["“”]'}


def find_verbatim(text: str, wanted: str, ignore_case: bool = False, whole_word: bool = False) -> str | None:
    """Return the passage exactly as it appears in text, tolerating only spacing and quote marks."""
    words = wanted.split()
    if not words:
        return None
    pattern = r"\s+".join("".join(_QUOTE_VARIANTS.get(char, re.escape(char)) for char in word) for word in words)
    if whole_word:
        # ASCII boundaries only: "G2" is not in "G20", but it is in "用G2测试".
        if re.match(r"[A-Za-z0-9]", words[0]):
            pattern = r"(?<![A-Za-z0-9])" + pattern
        if re.search(r"[A-Za-z0-9]$", words[-1]):
            pattern += r"(?![A-Za-z0-9])"
    match = re.search(pattern, text, re.IGNORECASE if ignore_case else 0)
    return match.group(0) if match else None


def find_in(messages: Iterable[sqlite3.Row], wanted: str | None) -> str | None:
    wanted = (wanted or "").strip()
    if not wanted:
        return None
    bodies = [str(message["body"] or "") for message in messages]
    for ignore_case in (False, True):
        for body in bodies:
            found = find_verbatim(body, wanted, ignore_case, whole_word=True)
            if found:
                return found
    return None


_UNIT = r"(?:个)?(?:分钟|小时|天|日|周|星期|月|年|minutes?|mins?|hours?|hrs?|days?|weeks?|months?|years?)"
_NUMBER = r"(?:\d+(?:\.\d+)?|[一二两三四五六七八九十半几]+|an?|one|two|three|four|five|six|a few|a couple(?: of)?|several)"
_DURATION = re.compile(
    rf"(?:within |in )?(?:the )?(?:next )?(?:about |around |约|大约)?(?:{_NUMBER}(?:\s*(?:-|–|~|to|到|至)\s*{_NUMBER})?[\s-]*{_UNIT}|hour)(?:左右| or so)?", re.IGNORECASE
)
_VAGUE = re.compile(r"now|right now|just|just now|later|soon|asap|recently|currently|现在|刚刚|刚才|稍后|尽快|最近", re.IGNORECASE)
# "10月" and "5日" are dates; the same characters as a count are "10个月" and "5天".
_CALENDAR = re.compile(r"\d{1,2}(?:月|日)|\d{4}年")
_CONDITION = re.compile(r"^(?:待|等|until\b|once\b|after\b|when\b|if\b|pending\b)", re.IGNORECASE)


def check_date(messages: Iterable[sqlite3.Row], value: str | None) -> str | None:
    found = find_in(messages, value)
    if not found or _CONDITION.match(found) or _VAGUE.fullmatch(found):
        return None
    if _DURATION.fullmatch(found) and not _CALENDAR.fullmatch(found):
        return None
    return found


def check_tags(messages: list[sqlite3.Row], tags: RawTags) -> dict[str, list[str]]:
    return {
        name: list(dict.fromkeys(filter(None, (find_in(messages, value) for value in values))))
        for name, values in tags.model_dump().items()
    }


# --- Service -----------------------------------------------------------------------

@dataclass(frozen=True)
class Segment:
    channel_id: str
    messages: list[sqlite3.Row]  # Readable messages only.
    context: list[sqlite3.Row]
    input_hash: str

    @property
    def anchor(self) -> str:
        return self.messages[0]["zoom_message_id"]


class AssistantService:
    def __init__(
        self, db: Database, ai: TopicAIService, sync: SyncService, tokens: TokenStore,
        config_path: Path, export_dir: Path,
    ):
        self.db = db
        self.ai = ai
        self.sync = sync
        self.tokens = tokens
        self.config_path = config_path
        self.export_dir = export_dir
        self._running = threading.Lock()

    def config(self) -> AssistantConfig:
        return load_assistant_config(self.config_path)

    def confirmed_channels(self, config: AssistantConfig) -> list[sqlite3.Row]:
        marks = ",".join("?" * len(config.channel_ids))
        with self.db.connect() as connection:
            return connection.execute(
                f"""SELECT c.*,s.covered_from_at,s.sync_watermark_at,s.last_success_at,s.last_error
                    FROM channels c LEFT JOIN sync_cursors s ON s.channel_id=c.id
                    WHERE c.id IN ({marks}) ORDER BY c.name,c.id""",
                config.channel_ids,
            ).fetchall()

    def history_since(self) -> str:
        return self.db.get_setting("assistant_history_since") or ""

    def earliest_since(self, config: AssistantConfig) -> datetime:
        """Conversations before this were never processed. Fixed once, so segments keep their edges."""
        return parse_zoom_time(self.history_since()) - timedelta(days=config.backfill_days)

    # --- Segments ---

    def segments(self, channel_id: str, config: AssistantConfig) -> list[Segment]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM messages WHERE channel_id=? AND sent_at>=? ORDER BY sent_at,zoom_message_id",
                (channel_id, self.earliest_since(config).strftime("%Y-%m-%dT%H:%M:%SZ")),
            ).fetchall()
            # Deleted and encrypted messages still count as activity when splitting.
            groups: list[list[sqlite3.Row]] = []
            previous: datetime | None = None
            count = chars = 0
            for row in rows:
                sent_at = parse_zoom_time(row["sent_at"])
                size = len(row["body"] or "")
                gap = previous is None or sent_at - previous > timedelta(hours=ASSISTANT_SEGMENT_GAP_HOURS)
                if gap or count >= SEGMENT_MAX_MESSAGES or chars + size > SEGMENT_MAX_CHARS:
                    groups.append([])
                    count = chars = 0
                previous = sent_at
                count += 1
                chars += size
                if row["body_state"] == "readable" and not row["deleted_at"]:
                    groups[-1].append(row)

            result = []
            for group in filter(None, groups):
                known = {row["zoom_message_id"] for row in group}
                parents = sorted({row["reply_to_message_id"] for row in group} - known - {None, ""})
                context = connection.execute(
                    f"""SELECT * FROM messages WHERE channel_id=? AND body_state='readable' AND deleted_at IS NULL
                        AND zoom_message_id IN ({','.join('?' * len(parents))}) ORDER BY sent_at,zoom_message_id""",
                    (channel_id, *parents),
                ).fetchall()
                input_hash = canonical_hash([
                    ASSISTANT_PROMPT_VERSION,
                    [[row["zoom_message_id"], row["sender_name"], row["body"]] for row in group],
                    [[row["zoom_message_id"], row["body"]] for row in context],
                ])
                result.append(Segment(channel_id, group, context, input_hash))
        return result

    def pending_segments(self, channel_id: str, config: AssistantConfig) -> list[Segment]:
        with self.db.connect() as connection:
            done = {
                row["anchor_message_id"]: row["input_hash"] for row in connection.execute(
                    "SELECT * FROM assistant_segments WHERE channel_id=? AND status='succeeded'", (channel_id,)
                )
            }
        return [segment for segment in self.segments(channel_id, config) if done.get(segment.anchor) != segment.input_hash]

    # --- Running ---

    def after_sync(self) -> dict[str, Any]:
        """Check for deletions now, then extract in the background so the sync can return."""
        try:
            config = self.config()
        except AssistantConfigError as error:
            return {"status": "not_configured", "detail": str(error)}
        self.recheck_deletions(config)
        threading.Thread(target=self.run, name="assistant-extraction", daemon=True).start()
        return {"status": "started"}

    def recheck_deletions(self, config: AssistantConfig) -> None:
        errors = []
        for channel in self.confirmed_channels(config):
            try:
                self.sync.recheck_channel(channel["id"], config.deletion_recheck_days)
            except Exception as error:
                errors.append({"channel": channel["name"], "message": str(error)[:300]})
        self.db.set_setting("assistant_deletion_check", json.dumps(
            {"checked_at": iso_micro(utc_now()), "errors": errors}, ensure_ascii=False
        ))

    def run(self) -> dict[str, Any]:
        if not self._running.acquire(blocking=False):
            return {"status": "already_running"}
        try:
            result = self._run()
            self.db.set_setting("assistant_last_run_error", "")
            return result
        except Exception as error:
            detail = f"{type(error).__name__}: {str(error)[:300]}"
            self.db.set_setting("assistant_last_run_error", detail)
            return {"status": "failed", "detail": detail}
        finally:
            self._running.release()

    def _run(self) -> dict[str, Any]:
        config = self.config()
        self.reconcile(config)
        pending = [
            segment for channel in self.confirmed_channels(config)
            for segment in self.pending_segments(channel["id"], config)
        ]
        failed = 0
        if pending:
            settings = self.ai._resolved_settings()
            if not settings.configured:
                raise RuntimeError("OpenAI API key is not configured.")
            # Newest first: the next report needs today's conversations before the backlog.
            pending.sort(key=lambda segment: segment.messages[-1]["sent_at"], reverse=True)
            with ThreadPoolExecutor(EXTRACTION_WORKERS) as pool:
                failed = list(pool.map(lambda segment: self._process(segment, config, settings), pending)).count(False)
        path = self.export()
        return {"status": "completed", "processed": len(pending) - failed, "failed": failed, "export": str(path)}

    def _process(self, segment: Segment, config: AssistantConfig, settings: OpenAISettings) -> bool:
        error_text = None
        try:
            redactor = Redactor()
            extraction = self._extract(segment, redactor, settings)
            self._store(segment, extraction, redactor, config)
        except Exception as error:
            # The type only: an error message can echo message text.
            error_text = type(error).__name__
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO assistant_segments(channel_id,anchor_message_id,input_hash,status,error,processed_at)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(channel_id,anchor_message_id) DO UPDATE SET
                   input_hash=excluded.input_hash,status=excluded.status,error=excluded.error,
                   processed_at=excluded.processed_at""",
                (segment.channel_id, segment.anchor, segment.input_hash,
                 "failed" if error_text else "succeeded", error_text, iso_micro(utc_now())),
            )
        return error_text is None

    def _extract(self, segment: Segment, redactor: Redactor, settings: OpenAISettings) -> DigestExtraction:
        refs = {row["zoom_message_id"]: f"C{index}" for index, row in enumerate(segment.context, 1)}
        refs.update({row["zoom_message_id"]: f"M{index}" for index, row in enumerate(segment.messages, 1)})

        def describe(row: sqlite3.Row) -> dict[str, Any]:
            return {
                "ref": refs[row["zoom_message_id"]],
                "sent_at": row["sent_at"],
                "sender": redactor.redact(display_name(row)),
                "reply_to": refs.get(row["reply_to_message_id"]),
                "text": redactor.redact(row["body"]),
            }

        content = json.dumps({
            "context": [describe(row) for row in segment.context],
            "messages": [describe(row) for row in segment.messages],
        }, ensure_ascii=False)
        usage = None
        error_text = None
        try:
            response = self._call_openai(content, settings)
            usage = response.usage
            if response.output_parsed is None:
                raise RuntimeError("OpenAI returned no digest output.")
            return response.output_parsed
        except Exception as error:
            error_text = type(error).__name__
            raise
        finally:
            with self.db.connect() as connection:
                connection.execute(
                    """INSERT INTO assistant_ai_audit(called_at,purpose,source,content_type,redaction_level,
                         input_content_hash,model,input_tokens,output_tokens,status,error)
                       VALUES(?,'digest_and_fact_extraction',?,'redacted_original',?,?,?,?,?,?,?)""",
                    (iso_micro(utc_now()), SOURCE, REDACTION_LEVEL, canonical_hash(content), settings.model,
                     getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None),
                     "failed" if error_text else "succeeded", error_text),
                )

    def _call_openai(self, content: str, settings: OpenAISettings) -> Any:
        from openai import OpenAI

        options: dict[str, Any] = {"api_key": settings.api_key, "timeout": 180.0, "max_retries": 2}
        if settings.base_url:
            options["base_url"] = settings.base_url
        return OpenAI(**options).responses.parse(
            model=settings.model,
            instructions=PROMPT_PATH.read_text(encoding="utf-8"),
            input=content,
            text_format=DigestExtraction,
            store=False,
        )

    # --- Storing ---

    def _store(self, segment: Segment, extraction: DigestExtraction, redactor: Redactor, config: AssistantConfig) -> None:
        by_ref = {f"M{index}": row for index, row in enumerate(segment.messages, 1)}
        claimed: set[str] = set()
        topics: list[tuple[ExtractedDigest, list[sqlite3.Row]]] = []
        for topic in extraction.topics:
            wanted = [*topic.message_refs, *(item.quote_ref for item in topic.items)]
            refs = {ref for ref in wanted if ref in by_ref} - claimed
            claimed |= refs
            if refs:
                topics.append((topic, [row for ref, row in by_ref.items() if ref in refs]))

        segment_ids = {row["zoom_message_id"] for row in segment.messages}
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            channel_name = connection.execute(
                "SELECT name FROM channels WHERE id=?", (segment.channel_id,)
            ).fetchone()["name"]
            existing = {
                row["id"]: set(json.loads(row["source_ids_json"])) for row in connection.execute(
                    "SELECT id,source_ids_json FROM assistant_digests WHERE channel_id=? AND deleted=0",
                    (segment.channel_id,),
                )
            }
            existing = {digest_id: ids for digest_id, ids in existing.items() if ids & segment_ids}
            new_ids = [{row["zoom_message_id"] for row in messages} for _, messages in topics]
            matches = match_pairs(
                (len(ids & old_ids), index, digest_id)
                for index, ids in enumerate(new_ids) for digest_id, old_ids in existing.items()
            )
            for digest_id in existing.keys() - set(matches.values()):
                self._retire_digest(connection, digest_id, "no_longer_relevant")
            for index, (topic, messages) in enumerate(topics):
                digest_id = matches.get(index) or self._new_digest_id(connection, messages[0])
                source_ids = [row["zoom_message_id"] for row in messages]
                payload = {
                    "id": digest_id,
                    "source": SOURCE,
                    "subject": generalize(topic.subject),
                    "summary": generalize(topic.summary),
                    "key_points": [generalize(value) for value in topic.key_points],
                    "decisions": [generalize(value) for value in topic.decisions],
                    "open_questions": [generalize(value) for value in topic.open_questions],
                    "action_items": [generalize(value) for value in topic.action_items],
                    "raw_tags": check_tags(messages, topic.raw_tags),
                    "importance": topic.importance,
                    "schema_version": SCHEMA_VERSION,
                    "deleted": False,
                    **message_facts(messages, channel_name, config),
                }
                self._save(connection, "assistant_digests", payload, {
                    "channel_id": segment.channel_id, "source_ids_json": json.dumps(source_ids),
                })
                self._store_items(connection, digest_id, segment.channel_id, topic.items, messages, by_ref, redactor, config)

    @staticmethod
    def _new_digest_id(connection: sqlite3.Connection, first: sqlite3.Row) -> str:
        """Derived from the first message, so reprocessing from scratch gives the same ID."""
        attempt = 0
        while True:
            candidate = stable_id("zd", first["channel_id"], first["zoom_message_id"], *([str(attempt)] if attempt else []))
            if not connection.execute(
                "SELECT 1 FROM assistant_digests WHERE id=? AND deleted=0", (candidate,)
            ).fetchone():
                return candidate
            attempt += 1

    def _store_items(
        self, connection: sqlite3.Connection, digest_id: str, channel_id: str, items: list[ExtractedItem],
        messages: list[sqlite3.Row], by_ref: dict[str, sqlite3.Row], redactor: Redactor, config: AssistantConfig,
    ) -> None:
        cards: list[tuple[dict[str, Any], str]] = []
        seen: set[tuple[str, str]] = set()
        for item in items:
            card, message_id = build_card(item, digest_id, messages, by_ref, redactor, config)
            key = (card["type"], card["quote"] or card["title"])
            if key not in seen:
                seen.add(key)
                cards.append((card, message_id))

        existing = [
            (row["id"], row["source_message_id"], json.loads(row["payload_json"])) for row in connection.execute(
                "SELECT * FROM assistant_items WHERE digest_id=? AND deleted=0", (digest_id,)
            )
        ]
        matches = match_pairs(
            (card_similarity(card, message_id, old, old_message_id), index, item_id)
            for index, (card, message_id) in enumerate(cards) for item_id, old_message_id, old in existing
        )
        used = set(matches.values())
        for item_id, _, _ in existing:
            if item_id not in used:
                self._retire(connection, "assistant_items", item_id, "no_longer_relevant")
        for index, (card, message_id) in enumerate(cards):
            item_id = matches.get(index)
            attempt = 0
            while item_id is None:
                candidate = stable_id("zi", digest_id, card["type"], message_id, *([str(attempt)] if attempt else []))
                item_id = candidate if candidate not in used else None
                attempt += 1
            used.add(item_id)
            card["id"] = item_id
            self._save(connection, "assistant_items", card, {
                "digest_id": digest_id, "channel_id": channel_id, "type": card["type"], "source_message_id": message_id,
            })

    @staticmethod
    def _save(connection: sqlite3.Connection, table: str, payload: dict[str, Any], columns: dict[str, str]) -> None:
        """Insert or update; updated_at moves only when the published content changes."""
        content_hash = canonical_hash(payload)
        current = connection.execute(
            f"SELECT content_hash,deleted FROM {table} WHERE id=?", (payload["id"],)
        ).fetchone()
        values: dict[str, Any] = {**columns, "payload_json": json.dumps(payload, ensure_ascii=False)}
        if current is None or current["deleted"] or current["content_hash"] != content_hash:
            values.update(content_hash=content_hash, updated_at=iso_micro(utc_now()), deleted=0, deleted_reason=None)
        if current is None:
            values["id"] = payload["id"]
            connection.execute(
                f"INSERT INTO {table}({','.join(values)}) VALUES({','.join('?' * len(values))})", list(values.values())
            )
        else:
            connection.execute(
                f"UPDATE {table} SET {','.join(f'{name}=?' for name in values)} WHERE id=?",
                [*values.values(), payload["id"]],
            )

    @staticmethod
    def _retire(connection: sqlite3.Connection, table: str, object_id: str, reason: str) -> None:
        """Turn an object into a tombstone and drop its content."""
        content_hash = canonical_hash({"id": object_id, "deleted": True, "reason": reason})
        connection.execute(
            f"""UPDATE {table} SET deleted=1,deleted_reason=?,payload_json='{{}}',content_hash=?,updated_at=?
                WHERE id=? AND deleted=0""",
            (reason, content_hash, iso_micro(utc_now()), object_id),
        )

    def _retire_digest(self, connection: sqlite3.Connection, digest_id: str, reason: str) -> None:
        for row in connection.execute(
            "SELECT id FROM assistant_items WHERE digest_id=? AND deleted=0", (digest_id,)
        ).fetchall():
            self._retire(connection, "assistant_items", row["id"], reason)
        self._retire(connection, "assistant_digests", digest_id, reason)

    def reconcile(self, config: AssistantConfig) -> None:
        """Apply changes that need no AI: channel list, deletions, names, domains and links."""
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            names = {row["id"]: row["name"] for row in connection.execute("SELECT id,name FROM channels")}
            for row in connection.execute("SELECT DISTINCT channel_id FROM assistant_segments").fetchall():
                if row["channel_id"] not in config.channel_ids:
                    # Forget the progress, so adding the channel again publishes it again.
                    connection.execute("DELETE FROM assistant_segments WHERE channel_id=?", (row["channel_id"],))
            for digest in connection.execute("SELECT * FROM assistant_digests WHERE deleted=0").fetchall():
                if digest["channel_id"] not in config.channel_ids:
                    self._retire_digest(connection, digest["id"], "channel_not_confirmed")
                    continue
                source_ids = json.loads(digest["source_ids_json"])
                messages = connection.execute(
                    f"""SELECT * FROM messages WHERE channel_id=? AND deleted_at IS NULL AND body_state='readable'
                        AND zoom_message_id IN ({','.join('?' * len(source_ids))}) ORDER BY sent_at,zoom_message_id""",
                    (digest["channel_id"], *source_ids),
                ).fetchall()
                if not messages:
                    self._retire_digest(connection, digest["id"], "source_deleted")
                    continue
                payload = json.loads(digest["payload_json"])
                payload.update(message_facts(messages, names[digest["channel_id"]], config))
                self._save(connection, "assistant_digests", payload, {})
                live = {row["zoom_message_id"] for row in messages}
                for item in connection.execute(
                    "SELECT * FROM assistant_items WHERE digest_id=? AND deleted=0", (digest["id"],)
                ).fetchall():
                    if item["source_message_id"] not in live:
                        self._retire(connection, "assistant_items", item["id"], "source_deleted")
                        continue
                    card = json.loads(item["payload_json"])
                    card["link"] = message_link(config, digest["channel_id"], item["source_message_id"])
                    self._save(connection, "assistant_items", card, {})

    # --- Reading ---

    def page(
        self, kind: str, config: AssistantConfig, since: str, until: str,
        limit: int | None, after: tuple[str, str] = ("", ""), item_type: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], tuple[str, str] | None]:
        """One page of live objects and tombstones together, plus where the next page starts."""
        table = "assistant_digests" if kind == "digest" else "assistant_items"
        clauses = ["updated_at>=?", "updated_at<?", "(updated_at,id)>(?,?)"]
        parameters: list[Any] = [since, until, *after]
        # A channel removed from the list is hidden at once, before its tombstones are written.
        clauses.append(f"(deleted=1 OR channel_id IN ({','.join('?' * len(config.channel_ids))}))")
        parameters.extend(config.channel_ids)
        if item_type:
            clauses.append("type=?")
            parameters.append(item_type)
        sql = f"SELECT * FROM {table} WHERE {' AND '.join(clauses)} ORDER BY updated_at,id"
        if limit is not None:
            sql += " LIMIT ?"
            parameters.append(limit + 1)
        with self.db.connect() as connection:
            rows = connection.execute(sql, parameters).fetchall()
        more = limit is not None and len(rows) > limit
        rows = rows[:limit] if more else rows
        data = [published(row) for row in rows if not row["deleted"]]
        tombstones = [tombstone(row, kind) for row in rows if row["deleted"]]
        return data, tombstones, (rows[-1]["updated_at"], rows[-1]["id"]) if more else None

    def thread(self, digest_id: str, config: AssistantConfig) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Return (detail, tombstone); both are None for an unknown ID."""
        with self.db.connect() as connection:
            digest = connection.execute("SELECT * FROM assistant_digests WHERE id=?", (digest_id,)).fetchone()
            if digest is None:
                return None, None
            if digest["deleted"]:
                return None, tombstone(digest, "digest")
            if digest["channel_id"] not in config.channel_ids:
                return None, None
            items = connection.execute(
                "SELECT * FROM assistant_items WHERE digest_id=? AND deleted=0", (digest_id,)
            ).fetchall()
            source_ids = json.loads(digest["source_ids_json"])
            messages = connection.execute(
                f"""SELECT * FROM messages WHERE channel_id=? AND deleted_at IS NULL
                    AND zoom_message_id IN ({','.join('?' * len(source_ids))}) ORDER BY sent_at,zoom_message_id""",
                (digest["channel_id"], *source_ids),
            ).fetchall()
        cards = sorted((published(row) for row in items), key=lambda card: (card["occurred_at"], card["id"]))
        quotes: dict[str, list[str]] = {}
        for row in items:
            quote = json.loads(row["payload_json"])["quote"]
            if quote and quote not in quotes.setdefault(row["source_message_id"], []):
                quotes[row["source_message_id"]].append(quote)
        if not any(quotes.values()) and messages:
            quotes = {messages[0]["zoom_message_id"]: [generalize(messages[0]["body"])[:MAX_QUOTE_CHARS]]}
        excerpts = [
            {
                "sent_at": row["sent_at"], "sender": display_name(row), "text": text,
                "link": message_link(config, digest["channel_id"], row["zoom_message_id"]),
            }
            for row in messages for text in quotes.get(row["zoom_message_id"], [])
        ]
        return {**published(digest), "items": cards, "excerpts": excerpts}, None

    def source_message(self, channel_id: str, message_id: str) -> tuple[str, list[sqlite3.Row]] | None:
        """A confirmed channel's message with its neighbors, for the local evidence page."""
        if channel_id not in self.config().channel_ids:
            return None
        with self.db.connect() as connection:
            target = connection.execute(
                """SELECT m.*,c.name channel_name FROM messages m JOIN channels c ON c.id=m.channel_id
                   WHERE m.channel_id=? AND m.zoom_message_id=? AND m.deleted_at IS NULL""",
                (channel_id, message_id),
            ).fetchone()
            if target is None:
                return None
            key = (channel_id, target["sent_at"], target["zoom_message_id"])
            before = connection.execute(
                """SELECT * FROM messages WHERE channel_id=? AND (sent_at,zoom_message_id)<(?,?) AND deleted_at IS NULL
                   ORDER BY sent_at DESC,zoom_message_id DESC LIMIT 5""", key,
            ).fetchall()
            after = connection.execute(
                """SELECT * FROM messages WHERE channel_id=? AND (sent_at,zoom_message_id)>(?,?) AND deleted_at IS NULL
                   ORDER BY sent_at,zoom_message_id LIMIT 5""", key,
            ).fetchall()
        return target["channel_name"], [*reversed(before), target, *after]

    # --- Export and health ---

    def export(self) -> Path:
        """Write one immutable fallback file covering the same window a first pull would."""
        config = self.config()
        now = utc_now()
        since, until = iso_micro(now - timedelta(days=EXPORT_DAYS)), iso_micro(now)
        digests, digest_tombstones, _ = self.page("digest", config, since, until, None)
        items, item_tombstones, _ = self.page("item", config, since, until, None)
        content = {"digests": digests, "items": items, "tombstones": digest_tombstones + item_tombstones}
        run_id = uuid.uuid4().hex
        manifest = build_manifest(
            run_id=run_id, since=since, until=until, content=content,
            digests=len(digests), items=len(items), tombstones=len(content["tombstones"]),
        )
        self.export_dir.mkdir(parents=True, exist_ok=True)
        # The computer's own date, which is also the date of the assistant's report.
        path = self.export_dir / f"{SOURCE}_{now.astimezone():%Y-%m-%d}_{run_id}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"manifest": manifest, **content}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(temporary, 0o444)
        os.rename(temporary, path)  # Fails rather than overwrites on Windows.
        self.db.set_setting("assistant_last_export_at", iso_micro(utc_now()))
        return path

    def health(self) -> dict[str, Any]:
        with self.db.connect() as connection:
            last_sync = connection.execute(
                "SELECT MAX(finished_at) value FROM sync_runs WHERE status='completed'"
            ).fetchone()["value"]
        base = {
            "schema_version": SCHEMA_VERSION,
            "last_successful_sync_at": last_sync,
            "last_successful_export_at": self.db.get_setting("assistant_last_export_at"),
            "history_since": self.history_since(),
            "extraction_running": self._running.locked(),
        }
        try:
            config = self.config()
        except AssistantConfigError as error:
            return {"status": "error", **base, "coverage": None,
                    "record_counts": {"digests": 0, "items": 0, "tombstones": 0},
                    "errors": [{"code": "not_configured", "message": str(error)}]}

        errors: list[dict[str, Any]] = []
        auth_error = self.tokens.auth_error()
        if auth_error:
            errors.append({"code": "zoom_authorization", "message": str(auth_error.get("reason") or "Reconnect Zoom.")})
        check = json.loads(self.db.get_setting("assistant_deletion_check") or "{}")
        errors.extend({"code": "deletion_check_failed", **error} for error in check.get("errors", []))
        run_error = self.db.get_setting("assistant_last_run_error")
        if run_error:
            errors.append({"code": "extraction_failed", "message": run_error})

        channels = []
        rows = self.confirmed_channels(config)
        for missing in set(config.channel_ids) - {row["id"] for row in rows}:
            errors.append({"code": "channel_unknown", "message": f"Configured channel {missing} is not in the local catalog."})
        for row in rows:
            if not row["selected"] or not row["is_active"]:
                errors.append({"code": "channel_not_synced", "channel": row["name"],
                               "message": "The channel is confirmed but is not selected or no longer available for sync."})
            elif row["last_error"] or not row["last_success_at"]:
                errors.append({"code": "channel_sync_failed", "channel": row["name"],
                               "message": str(row["last_error"] or "The channel has never been synced.")[:300]})
            with self.db.connect() as connection:
                states = {item["body_state"]: item["count"] for item in connection.execute(
                    """SELECT body_state,COUNT(*) count FROM messages
                       WHERE channel_id=? AND sent_at>=? AND deleted_at IS NULL GROUP BY body_state""",
                    (row["id"], self.earliest_since(config).strftime("%Y-%m-%dT%H:%M:%SZ")),
                )}
                failed_anchors = {item["anchor_message_id"] for item in connection.execute(
                    "SELECT anchor_message_id FROM assistant_segments WHERE channel_id=? AND status='failed'", (row["id"],)
                )}
            pending = self.pending_segments(row["id"], config)
            failed = sum(segment.anchor in failed_anchors for segment in pending)
            if failed:
                errors.append({"code": "segments_failed", "channel": row["name"],
                               "message": f"{failed} conversation(s) could not be processed and will be retried after the next sync."})
            channels.append({
                "id": row["id"], "name": row["name"],
                "covered_from": row["covered_from_at"], "synced_until": row["sync_watermark_at"],
                "readable_messages": states.get("readable", 0),
                "encrypted_messages": states.get("encrypted", 0),
                "pending_segments": len(pending),
            })

        marks = ",".join("?" * len(config.channel_ids))
        counts = {"tombstones": 0}
        with self.db.connect() as connection:
            for name, table in (("digests", "assistant_digests"), ("items", "assistant_items")):
                counts[name] = connection.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE deleted=0 AND channel_id IN ({marks})", config.channel_ids
                ).fetchone()[0]
                counts["tombstones"] += connection.execute(f"SELECT COUNT(*) FROM {table} WHERE deleted=1").fetchone()[0]
        watermarks = [channel["synced_until"] for channel in channels]
        pending_total = sum(channel["pending_segments"] for channel in channels)
        return {
            "status": "error" if not any(watermarks) else "degraded" if errors or pending_total else "ok",
            **base,
            "coverage": {
                "from": iso_micro(self.earliest_since(config)),
                "until": min(watermarks) if watermarks and all(watermarks) else None,
                "channel_list_version": config.version,
                "pending_segments": pending_total,
                "deletions_checked_at": check.get("checked_at"),
                "channels": channels,
            },
            "record_counts": counts,
            "errors": errors,
        }


# --- Building objects ----------------------------------------------------------------

def match_pairs(scores: Iterable[tuple[float, int, str]]) -> dict[int, str]:
    """Pair new objects with existing ones, best score first; a score of 0 never pairs."""
    matches: dict[int, str] = {}
    for score, index, object_id in sorted(scores, key=lambda entry: (-entry[0], entry[1], entry[2])):
        if score > 0 and index not in matches and object_id not in matches.values():
            matches[index] = object_id
    return matches


def card_similarity(card: dict[str, Any], message_id: str, old: dict[str, Any], old_message_id: str) -> float:
    if card["type"] != old["type"]:
        return 0
    if card["quote"] and card["quote"] == old["quote"]:
        return 3
    title = difflib.SequenceMatcher(None, card["title"], old["title"]).ratio()
    if message_id == old_message_id:
        return 1 + title
    return title if title >= 0.6 else 0


def sender_email(row: sqlite3.Row) -> str:
    sender = json.loads(row["raw_json"]).get("sender")
    if isinstance(sender, dict):
        sender = sender.get("email")
    return sender.strip().lower() if isinstance(sender, str) and "@" in sender else ""


def display_name(row: sqlite3.Row) -> str:
    # Some messages carry only an address; its local part identifies the person well enough.
    return str(row["sender_name"] or "").split("@")[0].strip() or sender_email(row).split("@")[0] or "(unknown)"


def message_link(config: AssistantConfig, channel_id: str, message_id: str) -> str:
    return config.message_link_template.format(
        channel_id=url_quote(channel_id, safe=""), message_id=url_quote(message_id, safe="")
    )


def message_facts(messages: list[sqlite3.Row], channel_name: str, config: AssistantConfig) -> dict[str, Any]:
    """Digest fields that come straight from the messages."""
    # True if any sender's domain is not internal; null when a sender has no address and nobody is
    # known to be external, because an unknown sender may be either.
    domains = [sender_email(row).rsplit("@", 1)[1] if sender_email(row) else None for row in messages]
    if any(domain and domain not in config.internal_domains for domain in domains):
        external: bool | None = True
    else:
        external = False if all(domains) else None
    return {
        "channel": channel_name,
        "participants": list(dict.fromkeys(display_name(row) for row in messages)),
        "external_participants": external,
        "first_at": messages[0]["sent_at"],
        "last_at": messages[-1]["sent_at"],
        "message_count": len(messages),
        "link": message_link(config, messages[0]["channel_id"], messages[0]["zoom_message_id"]),
    }


def build_card(
    item: ExtractedItem, digest_id: str, messages: list[sqlite3.Row], by_ref: dict[str, sqlite3.Row],
    redactor: Redactor, config: AssistantConfig,
) -> tuple[dict[str, Any], str]:
    """Keep only what the original messages support. Returns the card and its message ID."""
    cited = by_ref.get(item.quote_ref)
    ordered = sorted(messages, key=lambda row: row is not cited)  # The cited message first.
    source = cited if ordered[0] is cited else messages[-1]
    quote = None
    wanted = redactor.restore_quote(item.quote or "").strip()
    for row in ordered:
        found = find_verbatim(row["body"], wanted)
        if found:
            source, quote = row, found[:MAX_QUOTE_CHARS]
            break
    names = {display_name(row).casefold(): display_name(row) for row in messages}

    def person(value: str | None) -> str | None:
        return names.get((value or "").strip().casefold()) or find_in(messages, value)

    customer = find_in(messages, item.customer)
    confidence = round(item.confidence, 2)
    return {
        "id": "",
        "digest_id": digest_id,
        "source": SOURCE,
        "type": item.type,
        "title": generalize(item.title),
        "summary": generalize(item.summary),
        "status": item.status,
        "raw_tags": check_tags(messages, item.raw_tags),
        "owner": person(item.owner),
        "raised_by": person(item.raised_by) or (display_name(source) if quote else None),
        "customer": None if customer and customer.casefold() in names else customer,
        "date_mentioned": check_date(messages, item.date_mentioned),
        "occurred_at": source["sent_at"],
        "quote": quote,
        "confidence": confidence if quote else min(confidence, UNQUOTED_MAX_CONFIDENCE),
        "link": message_link(config, source["channel_id"], source["zoom_message_id"]),
        "schema_version": SCHEMA_VERSION,
        "deleted": False,
    }, source["zoom_message_id"]


def published(row: sqlite3.Row) -> dict[str, Any]:
    return {**json.loads(row["payload_json"]), "content_hash": row["content_hash"], "updated_at": row["updated_at"]}


def tombstone(row: sqlite3.Row, kind: str) -> dict[str, Any]:
    result = {
        "id": row["id"], "object": kind, "source": SOURCE, "deleted": True, "reason": row["deleted_reason"],
        "schema_version": SCHEMA_VERSION, "content_hash": row["content_hash"], "updated_at": row["updated_at"],
    }
    if kind == "item":
        result.update(digest_id=row["digest_id"], type=row["type"])
    return result
