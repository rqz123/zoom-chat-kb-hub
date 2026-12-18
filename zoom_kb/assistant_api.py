"""Read-only /api/v1 feed for the work assistant, served by the existing local service."""
from __future__ import annotations

import base64
import hmac
import html
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from .assistant import (
    ITEM_TYPES, AssistantConfig, AssistantConfigError, AssistantService, build_manifest, display_name, iso_micro,
)


def _fail(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return HTTPException(status, {"code": code, "message": message, **extra}, headers=headers)


def _parse_time(name: str, value: str) -> datetime:
    # An unescaped "+08:00" arrives as " 08:00".
    value = re.sub(r"(T\S+) (\d{2}:?\d{2})$", r"\1+\2", value.strip())
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise _fail(400, "invalid_time", f"{name} must be an ISO 8601 time.") from error
    if parsed.tzinfo is None:
        raise _fail(400, "invalid_time", f"{name} must include a time zone.")
    return parsed


def _encode_cursor(payload: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_cursor(value: str, kind: str) -> dict[str, Any]:
    try:
        payload = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        valid = payload["kind"] == kind and all(
            isinstance(payload[name], str) for name in ("since", "until", "run_id", "at", "id")
        ) and (payload["type"] is None or payload["type"] in ITEM_TYPES)
    except (ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        raise _fail(400, "invalid_cursor", "cursor is not valid for this endpoint.")
    return payload


def _only(*allowed: str) -> Callable[[Request], None]:
    """Reject query parameters the endpoint does not define, so a dropped filter is never silently ignored."""
    def check(request: Request) -> None:
        unknown = sorted(set(request.query_params) - set(allowed))
        if unknown:
            raise _fail(400, "unknown_parameter", "Unsupported query parameter: " + ", ".join(unknown),
                        allowed=list(allowed))
    return check


def assistant_router(service: AssistantService, read_token: Callable[[], str | None], version: str) -> APIRouter:
    def authorize(authorization: str = Header("")) -> None:
        try:
            expected = read_token()
        except (OSError, RuntimeError):
            expected = None
        if not expected:
            raise _fail(503, "token_not_configured", "The assistant token has not been set up on this computer.")
        scheme, _, supplied = authorization.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip().encode(), expected.encode()):
            raise _fail(401, "unauthorized", "A valid bearer token is required.")

    def config() -> AssistantConfig:
        try:
            return service.config()
        except AssistantConfigError as error:
            raise _fail(503, "not_configured", str(error)) from error

    router = APIRouter()
    secured = [Depends(authorize)]

    @router.get("/api/v1/health", dependencies=[*secured, Depends(_only())])
    def health() -> dict[str, Any]:
        body = service.health()
        return {
            "manifest": build_manifest(
                run_id=uuid.uuid4().hex, since=None, until=None, content=body, **body["record_counts"]
            ),
            "version": version, **body,
        }

    def listing(
        kind: str, since: str | None, until: str | None, limit: int, cursor: str | None, item_type: str | None = None,
    ) -> dict[str, Any]:
        settings = config()
        after = ("", "")
        if cursor:
            state = _decode_cursor(cursor, kind)
            for name, value in (("since", since), ("until", until)):
                if value and iso_micro(_parse_time(name, value)) != state[name]:
                    raise _fail(400, "invalid_cursor", f"{name} does not match the cursor.")
            if item_type and item_type != state["type"]:
                raise _fail(400, "invalid_cursor", "type does not match the cursor.")
            since_text, until_text, run_id, item_type = state["since"], state["until"], state["run_id"], state["type"]
            after = (state["at"], state["id"])
        else:
            if not since:
                raise _fail(400, "invalid_time", "since is required.")
            start = _parse_time("since", since)
            end = _parse_time("until", until) if until else datetime.now(timezone.utc)
            if start > end:
                raise _fail(400, "invalid_window", "since must not be later than until.")
            earliest = service.earliest_since(settings)
            if start < earliest:
                raise _fail(400, "since_out_of_range", "since is earlier than the retained range.",
                            earliest_since=iso_micro(earliest))
            since_text, until_text, run_id = iso_micro(start), iso_micro(end), uuid.uuid4().hex

        data, tombstones, last = service.page(kind, settings, since_text, until_text, limit, after, item_type)
        next_cursor = _encode_cursor({
            "kind": kind, "since": since_text, "until": until_text, "run_id": run_id, "type": item_type,
            "at": last[0], "id": last[1],
        }) if last else None
        return {
            "manifest": build_manifest(
                run_id=run_id, since=since_text, until=until_text,
                content={"data": data, "tombstones": tombstones}, tombstones=len(tombstones),
                **{"digests" if kind == "digest" else "items": len(data)},
            ),
            "data": data, "tombstones": tombstones, "next_cursor": next_cursor,
        }

    @router.get("/api/v1/digest", dependencies=[*secured, Depends(_only("since", "until", "limit", "cursor"))])
    def digest(
        since: str | None = None, until: str | None = None,
        limit: int = Query(100, ge=1, le=500), cursor: str | None = None,
    ) -> dict[str, Any]:
        return listing("digest", since, until, limit, cursor)

    @router.get("/api/v1/items", dependencies=[*secured, Depends(_only("since", "until", "type", "limit", "cursor"))])
    def items(
        since: str | None = None, until: str | None = None, type: str | None = None,
        limit: int = Query(100, ge=1, le=500), cursor: str | None = None,
    ) -> dict[str, Any]:
        if type and type not in ITEM_TYPES:
            raise _fail(400, "invalid_type", "type must be one of: " + ", ".join(ITEM_TYPES))
        return listing("item", since, until, limit, cursor, type or None)

    @router.get("/api/v1/threads/{thread_id}", dependencies=[*secured, Depends(_only())])
    def thread(thread_id: str) -> dict[str, Any]:
        detail, removed = service.thread(thread_id, config())
        if detail is None and removed is None:
            raise _fail(404, "not_found", "Thread not found.")
        data, tombstones = [detail] if detail else [], [removed] if removed else []
        return {
            "manifest": build_manifest(
                run_id=uuid.uuid4().hex, since=None, until=None, content={"data": data, "tombstones": tombstones},
                digests=len(data), items=len(detail["items"]) if detail else 0, tombstones=len(tombstones),
            ),
            "data": data, "tombstones": tombstones, "next_cursor": None,
        }

    # Opened in a browser from a report, so it takes no token, like the rest of the local UI.
    @router.get("/source/messages/{channel_id}/{message_id}", include_in_schema=False)
    def source_message(channel_id: str, message_id: str) -> HTMLResponse:
        try:
            found = service.source_message(channel_id, message_id)
        except AssistantConfigError:
            found = None
        if found is None:
            raise HTTPException(404, "Message not found.")
        channel, messages = found
        blocks = "".join(
            f"<article{' class=target' if row['zoom_message_id'] == message_id else ''}>"
            f"<b>{html.escape(display_name(row))}</b> <time>{html.escape(row['sent_at'])}</time>"
            f"<p>{html.escape(row['body'] or '(no text)')}</p></article>"
            for row in messages
        )
        return HTMLResponse(
            "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>{html.escape(channel)}</title><style>body{{font:15px/1.5 system-ui;max-width:760px;margin:2rem auto;"
            "padding:0 1rem;color:#1f2933}article{padding:.6rem 1rem;border-left:3px solid #d8dee6;margin:.5rem 0}"
            ".target{border-color:#0b5cff;background:#eef4ff}time{color:#66727f;font-size:13px}"
            "p{margin:.25rem 0;white-space:pre-wrap;overflow-wrap:anywhere}</style>"
            f"<h1>{html.escape(channel)}</h1>{blocks}</html>",
            headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'", "Cache-Control": "no-store"},
        )

    return router
