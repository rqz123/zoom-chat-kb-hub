"""One-time setup and manual runs for the work assistant feed.

    python -m zoom_kb.assistant_cli setup        channel list, API token, OpenAI key
    python -m zoom_kb.assistant_cli show-token   print the token to give to the assistant
    python -m zoom_kb.assistant_cli extract      process synced conversations now
"""
from __future__ import annotations

import argparse
import json
import secrets
from datetime import date

from .ai_topics import TopicAIService
from .assistant import AssistantService
from .config import (
    ASSISTANT_CONFIG_EXAMPLE_PATH, ASSISTANT_CONFIG_PATH, ASSISTANT_EXPORT_DIR, DATA_DIR, DB_PATH,
    LEGACY_TOKEN_PATH, TOKEN_PATH, ZOOM_CLIENT_ID,
)
from .credentials import ASSISTANT_TOKEN, OPENAI_KEY, read_credential, write_credential
from .db import Database
from .sync import SyncService
from .token_store import TokenStore
from .zoom_client import ZoomClient


def setup(db: Database) -> None:
    if ASSISTANT_CONFIG_PATH.exists():
        print(f"Kept the existing channel list: {ASSISTANT_CONFIG_PATH}")
    else:
        config = json.loads(ASSISTANT_CONFIG_EXAMPLE_PATH.read_text(encoding="utf-8"))
        with db.connect() as connection:
            config["channels"] = [dict(row) for row in connection.execute(
                "SELECT id,name FROM channels WHERE selected=1 AND is_active=1 ORDER BY name"
            )]
        config["version"] = f"{date.today():%Y-%m-%d}.1"
        ASSISTANT_CONFIG_PATH.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Wrote {ASSISTANT_CONFIG_PATH} from the channels selected for sync:")
        for channel in config["channels"]:
            print(f"  - {channel['name']}")
        print("Remove any channel the assistant must not see, and change `version` whenever you edit the list.")

    if read_credential(ASSISTANT_TOKEN):
        print("Kept the existing assistant token.")
    else:
        write_credential(ASSISTANT_TOKEN, secrets.token_urlsafe(32))
        print(f"Created the assistant token in Windows Credential Manager ({ASSISTANT_TOKEN[0]}).")

    key_path = DATA_DIR / "openai_config.json"
    try:
        payload = json.loads(key_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {}
    key = payload.get("api_key") if isinstance(payload, dict) else None
    if key:
        write_credential(OPENAI_KEY, key)
        if read_credential(OPENAI_KEY) != key:
            raise SystemExit("The OpenAI key could not be verified in Credential Manager; the file was left unchanged.")
        payload["api_key"] = ""
        key_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Moved the OpenAI key from {key_path} to Windows Credential Manager ({OPENAI_KEY[0]}).")
    elif read_credential(OPENAI_KEY):
        print("The OpenAI key is already in Windows Credential Manager.")
    else:
        print(f"No OpenAI key found in {key_path}; nothing was moved.")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m zoom_kb.assistant_cli")
    parser.add_argument("command", choices=("setup", "show-token", "extract"))
    command = parser.parse_args().command
    if command == "show-token":
        token = read_credential(ASSISTANT_TOKEN)
        if not token:
            raise SystemExit("No token yet. Run setup first.")
        print(token)
        return
    db = Database(DB_PATH)
    db.initialize()
    if command == "setup":
        setup(db)
        return
    tokens = TokenStore(TOKEN_PATH, LEGACY_TOKEN_PATH)
    service = AssistantService(
        db, TopicAIService(db), SyncService(db, ZoomClient(tokens, ZOOM_CLIENT_ID)), tokens,
        ASSISTANT_CONFIG_PATH, ASSISTANT_EXPORT_DIR,
    )
    print(json.dumps(service.run(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
