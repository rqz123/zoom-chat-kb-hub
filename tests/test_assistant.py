import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from zoom_kb.assistant import (
    AssistantService, DigestExtraction, ExtractedDigest, ExtractedItem, RawTags, iso_micro,
)
from zoom_kb.assistant_api import assistant_router
from zoom_kb.db import Database
from zoom_kb.redaction import Redactor, generalize
from zoom_kb.sync import SyncService


TOKEN = "test-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
START = (datetime.now(timezone.utc) - timedelta(days=3)).replace(minute=0, second=0, microsecond=0)


def tags(products=(), versions=(), features=()):
    return RawTags(products=list(products), versions=list(versions), features=list(features))


def item(**values):
    base = dict(
        type="progress", title="标题", summary="摘要", status="open", raw_tags=tags(), owner=None, raised_by=None,
        customer=None, date_mentioned=None, quote=None, quote_ref="M1", confidence=0.9,
    )
    return ExtractedItem(**{**base, **values})


def topic(refs, items=(), **values):
    base = dict(
        subject="主题", summary="摘要", key_points=[], decisions=[], open_questions=[], action_items=[],
        raw_tags=tags(), importance="medium", message_refs=list(refs), items=list(items),
    )
    return ExtractedDigest(**{**base, **values})


class AssistantTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.db = Database(root / "test.db")
        self.db.initialize()
        with self.db.connect() as connection:
            for channel in ("c1", "c2"):
                connection.execute(
                    "INSERT INTO channels(id,name,selected,last_seen_at) VALUES(?,?,1,'now')", (channel, f"Channel {channel}")
                )
        self.config_path = root / "assistant.json"
        self.write_config(["c1"])
        self.zoom = Mock()
        self.sync = SyncService(self.db, self.zoom)
        self.ai = Mock()
        self.ai._resolved_settings.return_value = SimpleNamespace(configured=True, model="test-model", api_key="k", base_url="")
        tokens = Mock()
        tokens.auth_error.return_value = None
        self.service = AssistantService(self.db, self.ai, self.sync, tokens, self.config_path, root / "exports")
        self.requests = []
        self.reply = lambda request: []
        self.service._call_openai = self.fake_openai
        app = FastAPI()
        app.include_router(assistant_router(self.service, lambda: TOKEN, "test"))
        self.http = TestClient(app)

    def fake_openai(self, content, settings):
        request = json.loads(content)
        self.requests.append(request)
        return SimpleNamespace(
            output_parsed=DigestExtraction(topics=self.reply(request)),
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    def write_config(self, channels, **changes):
        self.config_path.write_text(json.dumps({
            "version": "1", "channels": [{"id": channel, "name": channel} for channel in channels],
            "internal_domains": ["dten.com"], "backfill_days": 35, "deletion_recheck_days": 30,
            "message_link_template": "http://127.0.0.1:8765/source/messages/{channel_id}/{message_id}", **changes,
        }), encoding="utf-8")

    def message(self, message_id, minutes, body="hello", sender="a@dten.com", name="Alice", **extra):
        return {
            "id": message_id, "message": body, "sender": sender, "sender_display_name": name,
            "date_time": (START + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ"), **extra,
        }

    def store(self, *messages, channel="c1"):
        self.sync._store_channel_messages(channel, list(messages))

    def get(self, path, status=200, **params):
        response = self.http.get(path, params=params, headers=HEADERS)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def listing(self, name, **params):
        return self.get(f"/api/v1/{name}", **{"since": iso_micro(START - timedelta(days=1)), **params})

    def run_ok(self, failed=0):
        result = self.service.run()
        self.assertEqual((result["status"], result.get("failed")), ("completed", failed), result)
        return result


class SegmentTests(AssistantTestCase):
    def test_splits_only_after_more_than_two_quiet_hours(self):
        self.store(self.message("a", 0), self.message("b", 120), self.message("c", 241))
        segments = self.service.segments("c1", self.service.config())
        self.assertEqual([[row["zoom_message_id"] for row in s.messages] for s in segments], [["a", "b"], ["c"]])

    def test_encrypted_and_deleted_messages_keep_a_conversation_together(self):
        self.store(self.message("a", 0), self.message("x", 100, "[This is an encrypted message]"), self.message("b", 200))
        segments = self.service.segments("c1", self.service.config())
        self.assertEqual([[row["zoom_message_id"] for row in s.messages] for s in segments], [["a", "b"]])

    def test_reply_to_an_earlier_segment_gets_its_root_as_context(self):
        self.store(self.message("a", 0, "root"), self.message("b", 600, "reply", reply_main_message_id="a"))
        self.run_ok()
        request = next(r for r in self.requests if r["context"])
        self.assertEqual([request["context"][0]["text"], request["messages"][0]["reply_to"]], ["root", "C1"])


class StabilityTests(AssistantTestCase):
    def test_rerun_changes_nothing_and_growth_keeps_ids(self):
        self.store(self.message("a", 0, "D7 ships Friday"))
        self.reply = lambda request: [topic(["M1"], [item(quote="D7 ships Friday")])]
        self.run_ok()
        digests, items = self.listing("digest"), self.listing("items")
        self.run_ok()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.listing("digest")["data"], digests["data"])

        self.store(self.message("b", 10, "Confirmed"))
        self.reply = lambda request: [topic(["M1", "M2"], [item(title="改写后的标题", quote="D7 ships Friday")])]
        self.run_ok()
        grown, grown_items = self.listing("digest"), self.listing("items")
        self.assertEqual([d["id"] for d in grown["data"]], [digests["data"][0]["id"]])
        self.assertEqual([i["id"] for i in grown_items["data"]], [items["data"][0]["id"]])
        self.assertNotEqual(grown["data"][0]["content_hash"], digests["data"][0]["content_hash"])
        self.assertGreater(grown["data"][0]["updated_at"], digests["data"][0]["updated_at"])
        self.assertEqual(grown["tombstones"] + grown_items["tombstones"], [])

    def test_ids_survive_reprocessing_from_scratch(self):
        self.store(self.message("a", 0, "one"), self.message("b", 5, "two"))
        self.reply = lambda request: [topic(["M1"], [item()]), topic(["M2"])]
        self.run_ok()
        before = {d["id"] for d in self.listing("digest")["data"]}
        with self.db.connect() as connection:
            for table in ("assistant_items", "assistant_digests", "assistant_segments"):
                connection.execute(f"DELETE FROM {table}")
        self.run_ok()
        self.assertEqual({d["id"] for d in self.listing("digest")["data"]}, before)
        self.assertEqual(len(before), 2)

    def test_dropped_topic_and_card_become_tombstones(self):
        self.store(self.message("a", 0, "one"), self.message("b", 5, "two"))
        self.reply = lambda request: [topic(["M1"], [item(title="甲"), item(type="risk", title="乙")]), topic(["M2"])]
        self.run_ok()
        self.store(self.message("c", 10, "three"))
        self.reply = lambda request: [topic(["M1", "M3"], [item(title="甲")])]
        self.run_ok()
        digests, items = self.listing("digest"), self.listing("items")
        self.assertEqual((len(digests["data"]), len(digests["tombstones"])), (1, 1))
        self.assertEqual((len(items["data"]), [t["type"] for t in items["tombstones"]]), (1, ["risk"]))
        self.assertTrue(all(t["deleted"] and "summary" not in t for t in digests["tombstones"]))

    def test_failed_extraction_is_retried_and_reported(self):
        self.store(self.message("a", 0))
        self.service._call_openai = Mock(side_effect=RuntimeError("secret text"))
        self.run_ok(failed=1)
        health = self.get("/api/v1/health")
        self.assertIn("segments_failed", [error["code"] for error in health["errors"]])
        self.assertNotIn("secret text", json.dumps(health))
        self.service._call_openai = self.fake_openai
        self.run_ok()
        self.assertEqual(self.get("/api/v1/health")["coverage"]["pending_segments"], 0)


class DeletionTests(AssistantTestCase):
    def test_message_missing_from_zoom_becomes_tombstone(self):
        kept, gone = self.message("a", 0, "keep"), self.message("b", 300, "remove")
        self.store(kept, gone)
        self.reply = lambda request: [topic(["M1"], [item(quote=request["messages"][0]["text"])])]
        self.run_ok()
        self.zoom.iter_messages.return_value = iter([kept])
        self.service.recheck_deletions(self.service.config())
        self.run_ok()
        digests, items = self.listing("digest"), self.listing("items")
        self.assertEqual((len(digests["data"]), [t["reason"] for t in digests["tombstones"]]), (1, ["source_deleted"]))
        self.assertEqual((len(items["data"]), len(items["tombstones"])), (1, 1))
        detail = self.get(f"/api/v1/threads/{digests['tombstones'][0]['id']}")
        self.assertEqual((detail["data"], len(detail["tombstones"])), ([], 1))

    def test_mass_disappearance_is_reported_not_applied(self):
        self.store(*(self.message(f"m{index}", index) for index in range(10)))
        self.zoom.iter_messages.return_value = iter([])
        self.service.recheck_deletions(self.service.config())
        with self.db.connect() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM messages WHERE deleted_at IS NOT NULL").fetchone()[0], 0)
        self.assertIn("deletion_check_failed", [error["code"] for error in self.service.health()["errors"]])

    def test_removed_channel_is_hidden_at_once_then_tombstoned_and_can_return(self):
        self.store(self.message("a", 0))
        self.reply = lambda request: [topic(["M1"], [item()])]
        self.run_ok()
        original = self.listing("digest")["data"][0]["id"]
        self.write_config(["c2"])
        hidden = self.listing("digest")
        self.assertEqual((hidden["data"], hidden["tombstones"]), ([], []))
        self.get(f"/api/v1/threads/{original}", status=404)
        self.run_ok()
        self.assertEqual([t["id"] for t in self.listing("digest")["tombstones"]], [original])
        self.write_config(["c1"])
        self.run_ok()
        restored = self.listing("digest")
        self.assertEqual(([d["id"] for d in restored["data"]], restored["tombstones"]), ([original], []))


class EvidenceTests(AssistantTestCase):
    def card(self, body, **values):
        self.store(self.message("a", 0, body))
        self.reply = lambda request: [topic(["M1"], [item(**values)])]
        self.run_ok()
        return self.listing("items")["data"][0]

    def test_unsupported_values_are_dropped(self):
        card = self.card(
            "G20 fails at Acme", quote="G20 broke at Acme", owner="Bob", customer="Contoso", date_mentioned="Friday",
            raw_tags=tags(["G2", "g20", "D7"], ["1.0"]), confidence=0.95,
        )
        self.assertEqual((card["quote"], card["confidence"]), (None, 0.5))
        self.assertEqual((card["owner"], card["customer"], card["date_mentioned"]), (None, None, None))
        self.assertEqual(card["raw_tags"], {"products": ["G20"], "versions": [], "features": []})

    def test_quote_keeps_original_spacing_and_length_limit(self):
        body = "It’s  broken\nagain " + "x" * 300
        card = self.card(body, quote="It's broken again " + "x" * 300)
        self.assertEqual(card["quote"], body[:200])
        self.assertEqual(card["raised_by"], "Alice")

    def test_quote_moves_to_the_message_that_contains_it(self):
        self.store(self.message("a", 0, "first"), self.message("b", 30, "second", name="Bob"))
        self.reply = lambda request: [topic(["M1", "M2"], [item(quote="second", quote_ref="M1")])]
        self.run_ok()
        card = self.listing("items")["data"][0]
        self.assertEqual(card["occurred_at"], self.message("b", 30)["date_time"])
        self.assertTrue(card["link"].endswith("/c1/b"))

    def test_dates(self):
        for body, value, expected in (
            ("10月27日发布", "10月27日", "10月27日"), ("下周三给", "下周三", "下周三"), ("by Friday", "friday", "Friday"),
            ("需要一周", "一周", None), ("takes 3-5 days", "3-5 days", None), ("要3-5天", "3-5天", None),
            ("待 PRD 更新后", "待 PRD 更新后", None), ("10月发布", "10月", "10月"), ("right now", "right now", None),
            ("in the next 14 days", "the next 14 days", None), ("a couple of days", "a couple of days", None),
            ("two weeks ago", "two weeks ago", "two weeks ago"), ("next year", "next year", "next year"), ("需10个月", "10个月", None),
        ):
            with self.subTest(body=body):
                self.assertEqual(self.card(body, date_mentioned=value)["date_mentioned"], expected)

    def test_external_participants_use_configured_domains(self):
        self.store(self.message("a", 0), self.message("b", 1, sender="j@acme.com", name="Jane"))
        self.reply = lambda request: [topic(["M1", "M2"])]
        self.run_ok()
        digest = self.listing("digest")["data"][0]
        self.assertEqual((digest["participants"], digest["external_participants"]), (["Alice", "Jane"], True))
        self.write_config(["c1"], internal_domains=["acme.com", "dten.com"])
        self.run_ok()
        self.assertIs(self.listing("digest")["data"][0]["external_participants"], False)
        self.assertEqual(len(self.requests), 1)

    def test_sender_without_address_makes_external_participants_unknown(self):
        self.store(self.message("a", 0), self.message("b", 1, sender="", name="Ghost"))
        self.reply = lambda request: [topic(["M1", "M2"])]
        self.run_ok()
        self.assertIsNone(self.listing("digest")["data"][0]["external_participants"])

    def test_unknown_query_parameters_are_rejected(self):
        for path, params in (("/api/v1/items", {"since": iso_micro(START - timedelta(days=1)), "product": "x"}),
                             ("/api/v1/digest", {"since": iso_micro(START - timedelta(days=1)), "type": "decision"}),
                             ("/api/v1/health", {"verbose": "1"})):
            with self.subTest(path=path):
                body = self.get(path, 400, **params)
                self.assertEqual(body["detail"]["code"], "unknown_parameter")

    def test_contact_details_and_secrets_never_reach_openai(self):
        body = "Call +1 408-555-1234 or mail jo@acme.com, password: hunter2 https://x.io/a?token=abc"
        self.store(self.message("a", 0, body))
        self.reply = lambda request: [topic(["M1"], [item(quote=request["messages"][0]["text"])], summary="联系 [EMAIL_1]")]
        self.run_ok()
        sent = json.dumps(self.requests)
        for value in ("555-1234", "jo@acme.com", "hunter2", "token=abc"):
            self.assertNotIn(value, sent)
        card = self.listing("items")["data"][0]
        self.assertIn(card["quote"], body)
        self.assertNotIn("hunter2", card["quote"])
        self.assertEqual(self.listing("digest")["data"][0]["summary"], "联系 [邮箱]")
        with self.db.connect() as connection:
            audit = dict(connection.execute("SELECT * FROM assistant_ai_audit").fetchone())
        self.assertEqual((audit["status"], audit["input_tokens"], audit["model"]), ("succeeded", 10, "test-model"))

    def test_redaction_leaves_versions_dates_and_case_numbers(self):
        text = "v2.10.1.234, fw 1.2.3-4567, case 00123456, 2026-12-16, D7X 75"
        self.assertEqual(Redactor().redact(text), text)
        self.assertEqual(generalize(text), text)


class ApiTests(AssistantTestCase):
    def test_token_is_required_everywhere(self):
        for path in ("health", "digest", "items", "threads/x"):
            self.assertEqual(self.http.get(f"/api/v1/{path}").status_code, 401)
            self.assertEqual(self.http.get(f"/api/v1/{path}", headers={"Authorization": "Bearer no"}).status_code, 401)

    def test_pages_cover_everything_once_including_tombstones(self):
        self.store(*(self.message(f"m{index}", index, f"text {index}") for index in range(5)))
        self.reply = lambda request: [topic([m["ref"]]) for m in request["messages"]]
        self.run_ok()
        with self.db.connect() as connection:
            connection.execute("UPDATE messages SET deleted_at='now' WHERE zoom_message_id='m2'")
        self.service.reconcile(self.service.config())
        seen, runs, cursor, pages = [], set(), None, 0
        until = iso_micro(datetime.now(timezone.utc))
        while True:
            params = {"limit": 2, "until": until, **({"cursor": cursor} if cursor else {})}
            page = self.listing("digest", **params)
            rows = page["data"] + page["tombstones"]
            self.assertLessEqual(len(rows), 2)
            self.assertEqual(page["manifest"]["counts"]["digests"], len(page["data"]))
            seen += [row["id"] for row in rows]
            runs.add(page["manifest"]["run_id"])
            pages += 1
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual((len(seen), len(set(seen)), len(runs), pages), (5, 5, 1, 3))

    def test_window_is_half_open(self):
        self.store(self.message("a", 0))
        self.reply = lambda request: [topic(["M1"])]
        self.run_ok()
        at = self.listing("digest")["data"][0]["updated_at"]
        self.assertEqual(len(self.listing("digest", since=at)["data"]), 1)
        self.assertEqual(len(self.listing("digest", until=at)["data"]), 0)

    def test_window_errors(self):
        now = datetime.now(timezone.utc)
        self.listing("digest", since=iso_micro(now - timedelta(days=30, minutes=10)))
        too_old = self.get("/api/v1/digest", status=400, since=iso_micro(now - timedelta(days=40)))
        self.assertEqual(too_old["detail"]["code"], "since_out_of_range")
        self.assertIn("earliest_since", too_old["detail"])
        self.get("/api/v1/digest", status=400)
        self.get("/api/v1/digest", status=400, since="2026-12-01T00:00:00")
        self.get("/api/v1/digest", status=400, since=iso_micro(now), cursor="broken")
        self.get("/api/v1/digest", status=422, since=iso_micro(now), limit=501)
        self.get("/api/v1/items", status=400, since=iso_micro(now), type="gossip")
        # An unescaped plus sign still works.
        raw = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        self.assertEqual(self.http.get(f"/api/v1/digest?since={raw}", headers=HEADERS).status_code, 200)

    def test_required_fields_thread_source_page_and_export(self):
        self.store(self.message("a", 0, "<b>D7</b> blocked"))
        self.reply = lambda request: [topic(["M1"], [item(type="blocker", quote="D7</b> blocked")])]
        result = self.run_ok()
        digest, card = self.listing("digest")["data"][0], self.listing("items", type="blocker")["data"][0]
        self.assertEqual(self.listing("items", type="risk")["data"], [])
        self.assertLessEqual({
            "id", "source", "channel", "subject", "participants", "external_participants", "first_at", "last_at",
            "message_count", "summary", "key_points", "decisions", "open_questions", "action_items", "raw_tags",
            "importance", "link", "schema_version", "content_hash", "updated_at", "deleted",
        }, digest.keys())
        self.assertLessEqual({
            "id", "digest_id", "source", "type", "title", "summary", "status", "raw_tags", "owner", "raised_by",
            "customer", "date_mentioned", "occurred_at", "quote", "confidence", "link", "schema_version",
            "content_hash", "updated_at", "deleted",
        }, card.keys())
        thread = self.get(f"/api/v1/threads/{digest['id']}")["data"][0]
        self.assertEqual((thread["items"][0]["id"], thread["excerpts"][0]["text"]), (card["id"], "D7</b> blocked"))
        page = self.http.get(card["link"].replace("http://127.0.0.1:8765", ""))
        self.assertEqual(page.status_code, 200)
        self.assertIn("&lt;b&gt;D7", page.text)
        self.assertEqual(self.http.get("/source/messages/c2/a").status_code, 404)
        path = Path(result["export"])
        self.addCleanup(path.chmod, 0o666)
        export = json.loads(path.read_text(encoding="utf-8"))
        self.assertRegex(path.name, r"^zoom_chat_\d{4}-\d{2}-\d{2}_[0-9a-f]{32}\.json$")
        self.assertEqual((export["digests"], export["items"], export["tombstones"]), ([digest], [card], []))

    def test_health_without_configuration(self):
        self.config_path.unlink()
        health = self.get("/api/v1/health")
        self.assertEqual((health["status"], health["errors"][0]["code"]), ("error", "not_configured"))
        self.get("/api/v1/digest", status=503, since=iso_micro(START))


if __name__ == "__main__":
    unittest.main()
