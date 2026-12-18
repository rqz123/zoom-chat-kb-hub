# Zoom Chat Knowledge Hub

Local-first, read-only MVP for indexing Zoom Team Chat channels and messages.

## Current milestone

- Import the existing Zoom OAuth token and protect it with Windows DPAPI.
- Refresh the authorized user's channel catalog.
- Classify selected channels as readable, encrypted, mixed, unknown, or inaccessible.
- Incrementally sync selected channels into SQLite with a five-minute overlap window.
- Detect direct mentions when the current Zoom user/member ID is configured.
- Use OpenAI Responses API Structured Outputs to turn multi-message windows into
  traceable conversation topics with problems, conclusions, open questions, and actions.
- Keep recent conversation topics for a configurable 7/14/30-day maturity period.
- Mark important topics with **Keep Tracking** so they remain visible after automatic archiving.
- Consolidate highly overlapping extractions and AI-confirmed follow-up conversations while preserving every source message and an auditable merge history.
- Automatically archive mature and historical conversations into source-language knowledge.
- Use multilingual embeddings, temporary query translation, lexical matching, and structured
  identifiers for hybrid knowledge search.
- Automatically create, update, relate, or flag conflicts while preserving immutable versions
  and original Zoom message evidence.
- Browse status, channels, recent conversation topics, knowledge, and mentions in a local web UI.

Topic extraction sends only selected, readable message windows to the configured
OpenAI API; encrypted placeholders are excluded and Responses calls use `store=False`.
The Conversation Topics **Switch Language** action sends only the structured topic
summary (not original Zoom messages) for Chinese/English translation. Translations
use `store=False` and are cached both in the browser session and in local SQLite.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

The first run imports the existing token from `..\work\.zoom_tokens.json` when present and stores a DPAPI-protected copy under `data\zoom-token.bin`.

If no token is available, open **Settings > Authorize Zoom**. The app uses public-client
OAuth with PKCE; no client secret is needed. The Zoom Marketplace app must have its public
client enabled and the exact callback `http://127.0.0.1:8765/oauth/zoom/callback` registered.
Set `ZOOM_PUBLIC_CLIENT_ID` before starting if using a different Marketplace app.
Zoom's current loopback guidance requires the numeric `127.0.0.1` address rather than
`localhost`. Authorization must finish in the same browser within ten minutes.
The server must remain running during authorization. Tokens are saved using Windows DPAPI;
access logging is disabled by the launch scripts so callback codes are not logged.
After authorization, refresh channels to verify the token has the required Team Chat access.

## Run as a local service

```powershell
.\start.cmd
```

The command starts the application in the background and waits for its health check.
Open <http://127.0.0.1:8765>. Standard output and errors are written under `data`.

Stop the service with:

```powershell
.\stop.cmd
```

The `.cmd` wrappers run the matching `.ps1` script with `-ExecutionPolicy Bypass`, so they
work even where Windows blocks running PowerShell scripts directly.

Running `start.ps1` again is safe: it reports the existing service instead of starting
a duplicate. `stop.ps1` validates the recorded process start time before stopping it,
so a stale PID cannot terminate an unrelated process.

The application binds to localhost only. It never sends Zoom chat messages, marks
messages as read, or downloads attachment contents. Channel selection and mention
workflow status are local-only changes.

## First-use workflow

1. Open **Channels & Readability**, then click **Refresh from Zoom**.
2. Choose the new-channel initial sync range: 30, 90 (default), or 180 days.
3. Select the channels you want to index.
4. Click **Test Selected Channels** to classify readable, encrypted, and mixed channels.
5. Open **Settings** and provide your Zoom member ID for accurate `@me` matching.
6. Click **Sync Selected Channels**. Future runs continue from each channel's successful watermark with a
   five-minute overlap and database deduplication.

Changing the initial range never deletes or automatically backfills existing data.
Previously initialized channels show an explicit backfill action when their recorded
coverage is shorter than the selected default.

The tool stores message bodies locally in SQLite. Protect the Windows account and
the `data` directory according to your organization's data-retention policy.

## OpenAI topic extraction

Configuration priority:

1. `OPENAI_API_KEY`, `OPENAI_MODEL`, and `OPENAI_BASE_URL`
2. JSON path in `OPENAI_CONFIG_FILE`
3. `data\openai_config.json`
4. `C:\Works\access-redmine\openai_config.json`

The API key is never copied into SQLite or returned by the UI. Topic calls use the
Responses API with `store=False`. Open **Conversation Topics** and click **Extract New Topics**.
Unchanged message windows are skipped by input hash. The extraction range always follows the
Knowledge maturity setting; there is no separate day selector. Mature topics are archived
automatically, and the one-time historical import is available from **Knowledge Base**.

The web interface is English. Open **Settings** to select the AI model tier, preferred query
language, and knowledge maturity period. Knowledge itself always remains in the original
conversation language. The default tier is `mid` (`gpt-5.6-luna`).
Model tiers are intentionally mapped in `zoom_kb/config.py`:

- `low`: `gpt-5-mini`
- `mid`: `gpt-5.6-luna`
- `high`: `gpt-5.6-terra`

AI summaries never replace source evidence. Conversation topics and knowledge items
retain links to the original Zoom Chat messages, which can be expanded verbatim in
the UI. Zoom threads are grouped with their root messages even when replies arrive
days later.

## Work assistant feed (`/api/v1`)

The local service also exposes a read-only feed for the Daily Cross-Source Insight assistant,
on the same address: `http://127.0.0.1:8765/api/v1`. There is no second port or process.

Set it up once on each computer, then restart the service:

```powershell
.\.venv\Scripts\python.exe -m zoom_kb.assistant_cli setup
.\stop.cmd
.\start.cmd
```

`setup` writes `data\assistant_config.json` from the channels selected for sync, creates the
assistant's token, and moves the OpenAI key from `data\openai_config.json` to Windows Credential
Manager. Review the channel list: only channels in that file are ever published. Change its
`version` whenever you edit it. Removing a channel hides it at once and tombstones its records
after the next sync.

Send the token as `Authorization: Bearer <token>`. It is stored under `ZoomHub-AssistantApi`, user
`work-assistant`; on the same Windows account, Python's `keyring.get_password` can read it, or print
it with `assistant_cli show-token`.

| Endpoint | Returns |
|---|---|
| `GET /api/v1/health` | Status, coverage for each channel, record counts, errors, `history_since` |
| `GET /api/v1/digest?since=&until=&limit=&cursor=` | One digest per subject within a conversation |
| `GET /api/v1/items?since=&until=&type=&limit=&cursor=` | Fact cards |
| `GET /api/v1/threads/{digest id}` | One digest with its cards and key excerpts |

- `since` is required; `until` defaults to now. A `since` before the retained range returns HTTP 400
  with code `since_out_of_range` and `earliest_since`.
- `limit` counts live records and tombstones together. `manifest.counts` and `content_hash` describe
  that one response. Keep following `next_cursor` until it is null.
- Any query parameter an endpoint does not list above returns HTTP 400 with code `unknown_parameter`.
- `external_participants` is `true` if any sender's email domain is not in `internal_domains`,
  `false` if every sender is internal, and `null` if a sender has no email and none is known to be external.
- A conversation ends after more than two hours without a message.
- Reading never calls OpenAI or Zoom. New data appears after **Sync Selected Channels**
  (`POST /api/sync-runs`), which then extracts in the background; `/health` shows `pending_segments`
  until it finishes. To sync every day, turn on **Settings → Automatic sync** and set a time (this
  computer's local time; off by default). It runs while the service is running; a time missed while
  the computer was off runs when the service is next running that day. A manual sync started while
  another is running returns HTTP 409.
- Each sync also re-reads the last 30 days of the published channels to find edited and deleted messages.
- Messages are redacted locally (contact details, secrets, card and ID numbers) before OpenAI sees
  them. Names are kept. Calls are recorded in the `assistant_ai_audit` table without their content.
- `link` opens the original message on a local page. Zoom does not document a link format for single
  messages; if you have one, set `message_link_template` (`{channel_id}`, `{message_id}`).
- After each extraction an immutable fallback file is written to `data\assistant_exports`.

## Test

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

