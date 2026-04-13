# Implementation Guide

This document contains everything needed to rebuild the `webex-export` CLI tool from scratch, without access to the original codebase or any prior context.

## 1. Goal

Build a Python CLI tool that exports a user's Cisco Webex messaging history (Direct Messages and group Spaces) as local Markdown files with downloaded file attachments. The tool should be resumable, incremental, and agent-friendly.

## 2. Webex API Reference

Base URL: `https://webexapis.com/v1`

Authentication: `Authorization: Bearer <token>` header on every request.

### Endpoints used

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/people/me` | GET | Get authenticated user's ID and display name |
| `/rooms?type=direct&sortBy=lastactivity&max=1000` | GET | List 1:1 Direct Message rooms |
| `/rooms?type=group&sortBy=lastactivity&max=1000` | GET | List group Spaces |
| `/teams/{teamId}` | GET | Get a team's name |
| `/people/{personId}` | GET | Get a person's display name and email |
| `/messages?roomId={id}&max=1000` | GET | List messages in a room (newest first) |
| File URLs from `message.files[]` | GET/HEAD | Download or resolve attachment filenames |

### Pagination

All list endpoints use RFC 5988 `Link` headers. Parse the `rel="next"` URL and follow it until absent. When following pagination, the original query params are embedded in the `next` URL — do not re-send them.

### Rate limiting

- Conservative: add 0.5s delay between every API call
- The API returns HTTP 429 with a `Retry-After` header — use `urllib3.Retry` with `respect_retry_after_header=True`
- Retry on 429, 500, 502, 503, 504 with exponential backoff (factor=2, max 5 retries)
- Set timeout=30s on normal requests, timeout=120s on file downloads

### Message structure

```json
{
  "id": "unique-message-id",
  "roomId": "room-id",
  "roomType": "direct" | "group",
  "personId": "sender-person-id",
  "personEmail": "sender@example.com",
  "created": "2024-01-15T14:30:00.000Z",
  "updated": "2024-01-15T14:35:00.000Z",  // only if edited
  "text": "Plain text fallback",
  "markdown": "Original markdown (only if sent as markdown)",
  "html": "<p>HTML rendering (always present for formatted messages)</p>",
  "parentId": "parent-message-id",  // only for thread replies
  "files": ["https://webexapis.com/v1/contents/..."]  // attachment URLs
}
```

Key behaviors:
- Messages API returns **newest first**. Reverse after fetching all pages to get chronological order.
- `markdown` field is only present when the sender explicitly used markdown. For formatted messages, `html` is always available. `text` is a plain-text fallback.
- `files` is an array but Webex currently only allows 1 file per message.
- `parentId` indicates a thread reply. The parent message may or may not be in the same page.
- `updated` differs from `created` when the message was edited.
- Rooms with deactivated accounts show `title: "Empty Title"`.

### File downloads

- File URLs in `message.files[]` require the Bearer token in the Authorization header.
- GET with `stream=True` for downloading. HEAD for filename resolution without body.
- Filename comes from `Content-Disposition` header (try `filename*=UTF-8''...` first, then `filename="..."`).
- URL-decode with `unquote_plus` (Webex uses `+` for spaces).
- HTTP 423 means the file is under malware scan — skip with a warning.
- Content-Disposition may contain path traversal (`../`) — always `os.path.basename()` the result.

### Room structure

- **Direct** rooms (`type=direct`): 1:1 chats. `title` is the other person's display name. Two participants.
- **Group** rooms (`type=group`): Spaces. `title` is user-defined. Multiple participants. May have a `teamId` field linking to a Team.
- **Teams**: organizational containers for Spaces. Fetched via `/teams/{teamId}`.

## 3. Technology Stack

- **Python 3.10+** (uses `X | Y` union types, `.removesuffix()`)
- **uv** as package manager
- **click** for CLI (subcommands, repeatable options, envvar support)
- **requests** for HTTP (Session with retry adapter)
- **hatchling** as build backend
- Source layout: `src/webex_export/`

### Project setup

```bash
uv init --name webex-export --python 3.10
uv add requests click
```

`pyproject.toml`:
```toml
[project]
name = "webex-export"
version = "0.2.0"
requires-python = ">=3.10"
dependencies = ["click>=8.3.2", "requests>=2.33.1"]

[project.scripts]
webex-export = "webex_export.cli:main"

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/webex_export"]
```

## 4. Architecture

### File layout

```
src/webex_export/
  __init__.py          # empty
  __main__.py          # from .cli import main; main()
  cli.py               # Click group + subcommands
  api_client.py        # WebexClient class + filename extraction
  exporter.py          # ChatExporter class + render functions + index/rebuild
  utils.py             # Pure functions: sanitize, parse, format, HTML→MD
```

### Module responsibilities

**`cli.py`** — Click-based CLI with subcommands: `chats`, `spaces`, `search`, `reindex`, `rebuild`. Each export subcommand resolves the token, creates a `WebexClient`, fetches rooms, filters them, and delegates to `ChatExporter`. No business logic — pure orchestration. Uses an `ExportOpts` dataclass to bundle shared options.

**`api_client.py`** — `WebexClient` class wrapping `requests.Session`. Handles auth, pagination, rate limiting, retries, file downloads. Caches person lookups. Module-level `_filename_from_headers()` extracts filenames from Content-Disposition with path traversal protection.

**`exporter.py`** — `ChatExporter` class handles the export flow per room: fetch messages, resolve attachments, render markdown, write files, save state. Module-level `render_markdown()` is a standalone function (no class dependency) so `rebuild` can call it without a WebexClient. Index generation and rebuild also at module level.

**`utils.py`** — Pure utility functions. `sanitize_filename()`, `parse_link_header()`, `parse_iso()`, `format_timestamp()`, `format_date()`, `set_file_dates()`, `html_to_markdown()`. The HTML parser is a subclass of `html.parser.HTMLParser`.

### Data flow

```
CLI (click)
  → WebexClient.list_rooms()
  → for each room:
      ChatExporter.export_room()
        → WebexClient.list_messages()
        → _resolve_deactivated_name()  (if "Empty Title")
        → _resolve_attachments()       (download/HEAD/skip)
        → _resolve_participants()      (People API for spaces)
        → render_markdown()            (standalone function)
        → write .md, .json, state files
  → ChatExporter.generate_index()
```

## 5. Output Structure

```
<output>/
  chats_index.md                  # sibling to chats/, not inside
  spaces_index.md                 # sibling to spaces/
  chats/
    Alice_Johnson.md              # markdown export
    Alice_Johnson.json            # raw API data (--json)
    Alice_Johnson/                # attachment folder
      report.pdf
      .file-map.json              # {url: local_filename}
      .export-state.json          # {room_id, last_message_id, message_count}
  spaces/
    Engineering/                  # team folder
      Backend_Chat.md
      Backend_Chat/
    Standalone_Space.md           # no team = flat at spaces/ root
    Standalone_Space/
```

## 6. Markdown Format

### Chat header

```markdown
# Chat with Alice Johnson

> Exported on 2024-01-15 14:30.
> 342 messages from 2023-01-01 to 2024-01-15.
> Participants: Alice Johnson (alice.johnson@example.com)
```

For spaces: `# Space: Engineering Chat`
For deactivated accounts: `# Chat with Alice Johnson *(deactivated account)*`

### Messages

```markdown
### 2024-01-15

**Alice Johnson** _14:30_
Message text here.

**You** _14:35_ _(edited)_
Reply with [attachment.pdf](Alice_Johnson/attachment.pdf)
![screenshot.png](Alice_Johnson/screenshot.png)
```

- Group by date with `### YYYY-MM-DD` headers
- `---` separator between date groups
- Sender: `**You**` for the authenticated user, display name for others
- Timestamps: local timezone, `HH:MM` format
- Edited: `_(edited)_` when `updated != created`
- Attachments: `![name](path)` for images, `[name](path)` for other files
- URL-encode paths with `urllib.parse.quote(name, safe='')`

### Thread rendering

Thread replies are pulled out of chronological order and grouped under their parent message:

```markdown
#### Thread: "What tools are you using for..."

**Alice Johnson** _14:30_
What tools are you using for the analysis?

**You** _2024-01-16 10:30_
Mostly Python with pandas.
```

Rules:
- Parent message is inside the thread block (not rendered separately)
- Thread title: first 30 chars of parent text, sanitized (replace `"` with `'`, strip leading `#`)
- Same-day replies: time only. Cross-date replies: `YYYY-MM-DD HH:MM`
- Orphan replies (parent not in export): render inline with `*(thread reply)*`
- Use `parentId` field to detect threads. Build three sets: `threads` (parent→replies), `skip_ids` (reply IDs to skip in main loop), `thread_parent_ids` (parents that have replies)

### Content extraction priority

```python
if msg.get("markdown"):
    text = msg["markdown"]
elif msg.get("html"):
    text = html_to_markdown(msg["html"])
else:
    text = msg.get("text") or ""
```

### HTML to Markdown converter

Use `html.parser.HTMLParser` subclass. Handle: `b`/`strong`, `i`/`em`, `code`, `pre`, `br`, `p`, `ul`/`ol`/`li` (with nesting), `a` (links), `blockquote`, `h1`-`h6`. Clean up excessive blank lines with `re.sub(r"\n{3,}", "\n\n", result)`.

## 7. Key Behaviors

### Incremental export (`--incremental`)

Always fetches all messages (to get `last_message_id`). Compares with stored state. If unchanged, skips re-rendering. Does NOT truncate the fetch — the previous approach of stopping at `since_id` caused data loss.

### Deferred downloads (`--skip-downloads`)

Uses HEAD requests to resolve filenames. Links are inserted into markdown. On a later run without the flag, only missing files are downloaded. The `.file-map.json` persists URL→filename mappings.

### File-map (`.file-map.json`)

A `{url: local_filename}` dict persisted per room.

- **Written incrementally**: saved to disk after each successful download or HEAD resolve (survives Ctrl+C)
- **Read on each export run**: if URL is in map and file exists on disk → skip entirely (no API call)
- **Dedup on load**: scan for duplicate values (multiple URLs → same filename). Keep first, delete rest. Removed URLs get re-downloaded with collision suffixes. This self-heals corrupt maps.
- **Passed to `download_file` as `expected_filename`**: when set and file exists → skip. When None → collision suffix logic runs.

### Deactivated accounts

Rooms with `title == "Empty Title"` get reconstructed names from `personEmail`: split at `@`, replace `.` and `-` with spaces, title-case. Mark as `*(deactivated account)*`.

### File timestamps (macOS)

- Creation date = message timestamp (via `SetFile -d` subprocess)
- Modification date = export time (left as-is after file write)
- `SetFile` may not be available — catch `FileNotFoundError` silently

### Person cache

`WebexClient._person_cache` caches `get_person()` results. In spaces, display names are resolved via People API only when the name equals the email prefix (unresolved). Cache prevents N+1 for the same person across messages.

### Safety limits

- Message cap: 500,000 per room
- Search context: max 50 lines
- Request timeout: 30s (normal), 120s (downloads)
- Path traversal: `os.path.basename()` + strip `..` on all extracted filenames
- No token in error messages

## 8. CLI Design (Click)

### Group structure

```python
@click.group(invoke_without_command=True)
@click.version_option(...)
def main(ctx):
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())
```

### Shared options pattern

Use a decorator function that chains `click.option()` calls. Apply to each subcommand. Options include `-t`/`--token` (with `envvar="WEBEX_TOKEN"`), `-o`/`--output`, `-s`/`--select` (multiple=True), `--list`, `--dry-run`, `--incremental`, `--skip-downloads`, `--json`, `-q`/`--quiet`.

### Subcommands

- `chats` — shared options only
- `spaces` — shared options + `--team` (multiple=True) + `--list-teams`
- `search` — positional `query` + `-o` + `-C`/`--context` (IntRange 0-50) + `--chats-only` / `--spaces-only`
- `reindex` — `-o` + `--chats-only` / `--spaces-only`
- `rebuild` — `-o` + `-s`/`--select` + `--chats-only` / `--spaces-only` + `-q`

### ExportOpts dataclass

Bundle shared click kwargs into a dataclass with helper methods: `resolve_client()`, `filter_rooms()`, `make_exporter()`, `log()`.

## 9. Index Files

- Location: `<output>/chats_index.md` and `<output>/spaces_index.md` (sibling to data dirs)
- Format: Markdown table sorted by message count descending
- Spaces index has an extra "Team" column
- Links include subdir prefix: `[Name](chats/Name.md)` or `[Name](spaces/Team/Name.md)`
- Merge on update: parse existing index rows, merge with new stats, re-sort, rewrite
- `reindex` command: rebuild from `.export-state.json` files found via `os.walk()`
- Shared rendering via `_render_index_lines()` function

## 10. Rebuild from JSON

The `rebuild` command re-renders markdown from `.json` files + `.file-map.json` without contacting Webex.

Key challenges:
- **my_id detection**: Read existing markdown, find `**You** _{timestamp}_` pattern, match against message personIds
- **Deactivated marker**: Parse first line of existing markdown for `*(deactivated account)*`
- **Room name**: Extract from `# Chat with Name` or `# Space: Name` in existing markdown
- **Attachment map**: Build from `.file-map.json` by mapping each message's `files[]` URLs to local filenames
- **Single file read**: Read existing markdown once for all metadata recovery

## 11. Search

Offline full-text search across exported `.md` files. Output format:

```
chats/Alice_Johnson.md:142
      141 | **You** _2024-01-09 12:08_
  >   142 | Matching line content here.
      143 |
```

- `file:line` on first line for agent navigation
- `>` marker on matching line
- Configurable context lines (`-C`)
- Skip `index.md` files
- Case-insensitive substring match

## 12. Edge Cases to Handle

- **Empty rooms**: Skip with log message, don't create files
- **Messages with files but no text**: Render attachment link with no text above it
- **Multiple files per message**: Render all links (Webex currently sends max 1, but the array supports more)
- **Filename collisions** (different URLs, same resolved name): Three layers of defense:
  1. `download_file()`: When `expected_filename` is None (URL not in file-map), the collision suffix loop runs — creates `attachment.gif`, `attachment_1.gif`, `attachment_2.gif` etc. Returns the actual filename used.
  2. `download_file()`: When `expected_filename` is given (URL is in file-map) and file exists on disk — skip download, return the name. This is the "same URL already downloaded" fast path.
  3. `_resolve_attachments()` on load: Scans file-map for duplicate values (multiple URLs → same filename). Removes the duplicates, keeps the first. Removed URLs will be re-downloaded on this run and get collision suffixes. This self-heals corrupt file-maps from older exports.
  
  The key insight: `expected_filename` is the discriminator. None means "new URL, figure out the name" (collision possible). Non-None means "file-map says this URL = this file" (trust it, skip if exists).
- **Same URL in multiple messages**: Same file shared/quoted in two messages. First download saves to file-map. Second occurrence: `known_name` is set (from file-map), file exists → counted as "already on disk". Both messages link to the same file. No duplicate download, no suffix needed. This is correct behavior — the file is identical.
- **UTF-8 filenames**: `Content-Disposition` may use RFC 5987 `filename*=UTF-8''...` encoding
- **Spaces in filenames**: URL-encode in markdown links (`%20`), decode with `unquote_plus` from headers
- **Long filenames**: `sanitize_filename()` truncates to 100 chars
- **Non-ASCII room names**: Sanitize to `[\w\s\-.]`, spaces to underscores
- **Malware scan (HTTP 423)**: Skip file, log warning
- **Token expiry mid-export**: Each room export is independent — others continue after a failure
- **Ctrl+C**: File-map saved incrementally, state saved per room — resume with `--incremental`

## 13. Surprising / Non-Obvious Implementation Details

Things that are easy to get wrong if reimplementing:

### Messages API returns newest-first
The Webex `/messages` endpoint returns messages in reverse chronological order. You must `all_messages.reverse()` after fetching all pages to get chronological order. Thread grouping and date headers depend on chronological order.

### `markdown` field is unreliable
Most Webex messages do NOT have a `markdown` field — it's only set when the sender explicitly used markdown syntax. The `html` field is always present for formatted messages. The correct priority is `markdown` > `html` (convert to markdown) > `text` (plain fallback). Getting this wrong produces flat text without lists, bold, links etc.

### Room title for Direct Messages is the other person's name
For `type=direct` rooms, Webex sets the `title` to the other person's display name. For deactivated accounts, it's "Empty Title". For `type=group` rooms, it's user-defined.

### `unquote_plus` not `unquote` for filenames
Webex encodes spaces as `+` in Content-Disposition filenames (form-encoding style), not as `%20` (URL-encoding). Using `urllib.parse.unquote` instead of `unquote_plus` leaves literal `+` in filenames. Both branches of the filename extraction (RFC 5987 `filename*=` and standard `filename=`) must use `unquote_plus`.

### URL-encode markdown link paths
Filenames with spaces break markdown link syntax: `![name](path with spaces/file.png)` renders as text. Must URL-encode: `![name](path%20with%20spaces/file.png)`. Use `quote(name, safe='')` for both the folder and filename segments.

### `stream=True` does not download the body
`requests.get(url, stream=True)` only fetches headers. The body isn't read until `iter_content()` is called. So `resp.close()` after checking `os.path.exists()` is cheap — no bandwidth waste. This is important for the "file already exists" fast path in `download_file`.

### Thread parent is also in `skip_ids` pattern
Thread rendering removes both replies AND the parent from the main chronological loop. The parent is rendered inside the `#### Thread` block, not in its normal date-section position. Three sets are needed: `threads` (parent→[replies]), `skip_ids` (reply IDs where parent is in export), `thread_parent_ids` (parents that have replies in export).

### `render_markdown` must be a standalone function
It was originally a `ChatExporter` method, but `rebuild` needs to call it without a `WebexClient`. Extracting it as a module-level function that takes `my_id` and `is_space` as parameters avoids the `__new__` hack of creating a half-initialized class instance.

### `rebuild` detects `my_id` from existing markdown
Without a token, there's no API call to determine which personId is "You". The rebuild command reads the existing markdown, finds `**You** _{timestamp}_` patterns, and matches against message timestamps to identify the user's personId.

### `SetFile` for macOS creation date
`os.utime()` can only set access time and modification time. On macOS, the creation date (birth time) requires the `SetFile -d` command from Xcode Command Line Tools. It may not be installed — catch `FileNotFoundError` silently. Format: `MM/DD/YYYY HH:MM:SS`.

### Index files are siblings, not children
`chats_index.md` lives next to `chats/`, not inside it. This means links in the index must include the subdirectory: `[Name](chats/Name.md)` not `[Name](Name.md)`. Easy to get wrong when changing the index location.

### Click `multiple=True` vs argparse `nargs="+"`
With click, repeatable options use `multiple=True` and the user writes `-s alice -s bob` (not `-s alice bob`). The result is a tuple, not a list. This affects the filter logic and the `ExportOpts` dataclass type (`tuple[str, ...]`).

### `common_options` decorator ordering
Click applies decorators bottom-to-top. The `common_options` function chains multiple `click.option()` calls in sequence. The order they appear in `--help` is reversed from the code order. This is cosmetic but can be confusing when debugging help output.

### File-map dedup uses `setdefault` trick
Detecting duplicate values in a dict (multiple keys → same value) in a single pass:
```python
seen = {}
dupes = [url for url, name in d.items()
         if name in seen or seen.setdefault(name, url) != url]
```
The `setdefault` returns the existing value if the key exists (triggering `!= url`), or sets and returns the new value (which equals `url`, so no match). Compact but non-obvious.
