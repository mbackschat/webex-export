import json
import os
import re
from urllib.parse import quote

from .api_client import WebexClient
from .utils import format_date, format_datetime_local, format_timestamp, html_to_markdown, sanitize_filename, set_file_dates

STATE_FILE = ".export-state.json"
_EMPTY_TITLES = ("Empty Title", "Unknown", "")


class ChatExporter:
    def __init__(
        self,
        client: WebexClient,
        output_dir: str,
        my_id: str,
        my_name: str,
        incremental: bool = False,
        download_attachments: bool = True,
        export_json: bool = False,
        is_space: bool = False,
        team_map: dict[str, str] | None = None,
        quiet: bool = False,
    ):
        self.client = client
        self.output_dir = output_dir
        self.my_id = my_id
        self.my_name = my_name
        self.incremental = incremental
        self.download_attachments = download_attachments
        self.export_json = export_json
        self.is_space = is_space
        self.team_map = team_map or {}
        self.quiet = quiet
        self.export_stats: list[dict] = []

    def _log(self, msg: str, **kwargs) -> None:
        if not self.quiet:
            print(msg, **kwargs)

    def export_room(self, room: dict, index: int, total: int) -> dict | None:
        """Export a single room. Returns stats dict or None on failure."""
        room_name = room.get("title", "Unknown")
        label = "space" if self.is_space else "chat"
        self._log(f"  Exporting {label} {index}/{total}: {room_name}...", flush=True)

        messages = self._fetch_messages(room, room_name, label)
        if messages is None:
            return None

        room_name, deactivated = self._resolve_deactivated_name(room_name, messages)
        sanitized = sanitize_filename(room_name)
        room_dir, att_dir, md_path, team_dir = self._resolve_paths(room, sanitized)

        os.makedirs(att_dir, exist_ok=True)

        if self.incremental:
            state = load_state(att_dir)
            if state and state.get("last_message_id") == messages[-1]["id"]:
                self._log(f"  No new messages, skipped.")
                return None

        attachment_map = self._resolve_attachments(messages, att_dir)
        participants = self._resolve_participants(messages, room_name)

        markdown = render_markdown(
            messages, room_name, sanitized, attachment_map,
            self.my_id, self.is_space, participants, deactivated,
        )
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(markdown)

        if self.export_json:
            json_path = os.path.join(room_dir, f"{sanitized}.json")
            with open(json_path, "w", encoding="utf-8") as f:
                json.dump(messages, f, indent=2, ensure_ascii=False)

        last_msg = messages[-1]
        set_file_dates(md_path, last_msg["created"])

        _save_state(att_dir, {
            "room_id": room["id"],
            "last_message_id": last_msg["id"],
            "last_message_created": last_msg["created"],
            "message_count": len(messages),
        })

        stats = {
            "name": room_name,
            "sanitized": sanitized,
            "message_count": len(messages),
            "last_message": last_msg["created"],
            "attachment_count": sum(len(v) for v in attachment_map.values()),
            "team_dir": team_dir,
            "deactivated": deactivated,
        }
        self.export_stats.append(stats)
        self._log(f"  -> {len(messages)} messages, {stats['attachment_count']} attachments")
        return stats

    def _fetch_messages(self, room: dict, room_name: str, label: str) -> list[dict] | None:
        try:
            messages = self.client.list_messages(room["id"])
        except Exception as e:
            self._log(f"  Error fetching messages for {room_name}: {e}")
            return None
        if not messages:
            self._log(f"  No messages in {label} {room_name}, skipped.")
            return None
        return messages

    def _resolve_deactivated_name(self, room_name: str, messages: list[dict]) -> tuple[str, bool]:
        if room_name not in _EMPTY_TITLES or self.is_space:
            return room_name, False
        for msg in messages:
            email = msg.get("personEmail", "")
            if msg.get("personId") != self.my_id and email:
                name = email.split("@")[0].replace(".", " ").replace("-", " ").title()
                self._log(f"  Resolved: {name} ({email}) [deactivated]")
                return name, True
        return room_name, False

    def _resolve_paths(self, room: dict, sanitized: str) -> tuple[str, str, str, str]:
        team_id = room.get("teamId")
        team_dir = self.team_map.get(team_id, "") if team_id else ""
        room_dir = os.path.join(self.output_dir, team_dir) if team_dir else self.output_dir
        att_dir = os.path.join(room_dir, sanitized)
        md_path = os.path.join(room_dir, f"{sanitized}.md")
        return room_dir, att_dir, md_path, team_dir

    def _resolve_participants(self, messages: list[dict], room_name: str) -> dict[str, dict]:
        participants = _extract_participants(messages, self.my_id)
        if self.is_space:
            for pid, info in participants.items():
                if info["name"] == info["email"].split("@")[0]:
                    person = self.client.get_person(pid)
                    if person and person["displayName"]:
                        info["name"] = person["displayName"]
        elif len(participants) == 1:
            pid = next(iter(participants))
            participants[pid]["name"] = room_name
        return participants

    def _resolve_attachments(self, messages: list[dict], dest_dir: str) -> dict[str, list[str]]:
        """Resolve attachment filenames and optionally download missing files."""
        msgs_with_files = [m for m in messages if m.get("files")]
        if not msgs_with_files:
            return {}

        file_map_path = os.path.join(dest_dir, ".file-map.json")
        file_map = _load_json(file_map_path, {})

        # Detect and clear duplicate filenames in file-map (data loss from older bug)
        seen_names: dict[str, str] = {}
        dupes = [url for url, name in file_map.items()
                 if name in seen_names or seen_names.setdefault(name, url) != url]
        if dupes:
            self._log(f"    Warning: {len(dupes)} duplicate filenames in file-map, will re-download.")
            for url in dupes:
                del file_map[url]
            _save_json(file_map_path, file_map)

        result: dict[str, list[str]] = {}
        total_files = sum(len(m.get("files", [])) for m in msgs_with_files)
        total_msgs = len(msgs_with_files)
        file_idx = 0
        downloaded = 0
        skipped = 0
        resolved = 0

        for msg_idx, msg in enumerate(msgs_with_files, 1):
            for file_url in msg["files"]:
                file_idx += 1
                known_name = file_map.get(file_url)
                tag = f"Attachment {file_idx}/{total_files} (msg {msg_idx}/{total_msgs})"

                if known_name and os.path.exists(os.path.join(dest_dir, known_name)):
                    result.setdefault(msg["id"], []).append(known_name)
                    skipped += 1
                    continue

                if self.download_attachments:
                    progress = f"    {tag} downloading..."
                    self._log(progress, end="\r", flush=True)
                    local_name, was_new = self.client.download_file(file_url, dest_dir, expected_filename=known_name)
                    if local_name:
                        if was_new:
                            clear = " " * len(progress)
                            self._log(f"\r{clear}\r    {tag}: {local_name}")
                            downloaded += 1
                        set_file_dates(os.path.join(dest_dir, local_name), msg["created"])
                        result.setdefault(msg["id"], []).append(local_name)
                        file_map[file_url] = local_name
                        _save_json(file_map_path, file_map)
                elif known_name:
                    result.setdefault(msg["id"], []).append(known_name)
                else:
                    progress = f"    {tag} resolving..."
                    self._log(progress, end="\r", flush=True)
                    filename = self.client.resolve_filename(file_url)
                    if filename:
                        clear = " " * len(progress)
                        self._log(f"\r{clear}\r    {tag}: {filename} (not downloaded)")
                        result.setdefault(msg["id"], []).append(filename)
                        file_map[file_url] = filename
                        _save_json(file_map_path, file_map)
                        resolved += 1

        parts = []
        if downloaded:
            parts.append(f"{downloaded} downloaded")
        if skipped:
            parts.append(f"{skipped} already on disk")
        if resolved:
            parts.append(f"{resolved} resolved (not downloaded)")
        if parts:
            self._log(f"    Attachments: {', '.join(parts)}.")
        return result

    def generate_index(self, index_path: str | None = None) -> None:
        """Generate or update index. Merges new/updated rows into existing table."""
        if not self.export_stats:
            return

        if not index_path:
            parent = os.path.dirname(self.output_dir)
            name = os.path.basename(self.output_dir)
            index_path = os.path.join(parent, f"{name}_index.md")

        has_teams = any(s.get("team_dir") for s in self.export_stats)

        # Load existing rows
        existing = _parse_index(index_path, has_teams)

        # Merge current stats
        subdir = os.path.basename(self.output_dir)
        for s in self.export_stats:
            team_dir = s.get("team_dir", "")
            inner_path = f"{team_dir}/{s['sanitized']}" if team_dir else s["sanitized"]
            link_path = f"{subdir}/{inner_path}"
            existing[link_path] = {
                "name": s["name"],
                "link_path": link_path,
                "message_count": s["message_count"],
                "last_message_date": format_date(s["last_message"]),
                "team_dir": team_dir,
            }

        rows = sorted(existing.values(), key=lambda r: r["message_count"], reverse=True)
        label = "Spaces" if self.is_space else "Chats"
        content = _render_index_lines(rows, label, has_teams)

        with open(index_path, "w", encoding="utf-8") as f:
            f.write(content)
        self._log(f"\nIndex written: {index_path}")


# --- Rendering (standalone, no client needed) ---


def render_markdown(
    messages: list[dict],
    room_name: str,
    sanitized: str,
    attachment_map: dict[str, list[str]],
    my_id: str,
    is_space: bool = False,
    participants: dict[str, dict] | None = None,
    deactivated: bool = False,
) -> str:
    """Render messages to a Markdown string."""
    first_date = format_date(messages[0]["created"])
    last_date = format_date(messages[-1]["created"])
    now = format_datetime_local()

    if is_space:
        title = f"# Space: {room_name}"
    else:
        mark = " *(deactivated account)*" if deactivated else ""
        title = f"# Chat with {room_name}{mark}"

    lines = [title, "", f"> Exported on {now}.", f"> {len(messages)} messages from {first_date} to {last_date}."]
    if participants:
        names = []
        for pid, info in sorted(participants.items(), key=lambda x: x[1]["name"]):
            entry = info["name"]
            if info.get("email"):
                entry += f" ({info['email']})"
            names.append(entry)
        lines.append(f"> Participants: {', '.join(names)}")
    lines.append("")

    threads, skip_ids, thread_parent_ids = _build_thread_index(messages)

    current_date = None
    after_thread = False
    for msg in messages:
        if msg["id"] in skip_ids:
            continue

        msg_date = format_date(msg["created"])

        if msg["id"] in thread_parent_ids:
            if after_thread and msg_date != current_date:
                current_date = msg_date
                lines.extend([f"### {msg_date}", ""])
            else:
                current_date = _emit_date_header(lines, msg_date, current_date)
            title_text = _extract_thread_title(msg)
            lines.extend([f'#### Thread: "{title_text}"', ""])
            _render_message(lines, msg, room_name, sanitized, attachment_map, my_id, participants=participants)
            parent_date = msg_date
            for reply in threads[msg["id"]]:
                _render_message(lines, reply, room_name, sanitized, attachment_map, my_id,
                                parent_date=parent_date, participants=participants)
            lines.extend(["---", ""])
            after_thread = True
            continue

        if after_thread and msg_date != current_date:
            # Date header would add another ---, but thread already closed with one
            current_date = msg_date
            lines.extend([f"### {msg_date}", ""])
        else:
            current_date = _emit_date_header(lines, msg_date, current_date)
        after_thread = False
        _render_message(lines, msg, room_name, sanitized, attachment_map, my_id, participants=participants)

    lines.append("")
    return "\n".join(lines)


def _build_thread_index(messages: list[dict]) -> tuple[dict, set, set]:
    threads: dict[str, list[dict]] = {}
    reply_ids: set[str] = set()
    for msg in messages:
        parent_id = msg.get("parentId")
        if parent_id:
            threads.setdefault(parent_id, []).append(msg)
            reply_ids.add(msg["id"])

    msg_ids = {m["id"] for m in messages}
    skip_ids = {m["id"] for m in messages if m["id"] in reply_ids and m.get("parentId") in msg_ids}
    thread_parent_ids = {pid for pid in threads if pid in msg_ids}
    return threads, skip_ids, thread_parent_ids


def _emit_date_header(lines: list[str], msg_date: str, current_date: str | None) -> str:
    if msg_date != current_date:
        if current_date is not None:
            lines.extend(["", "---", ""])
        lines.extend([f"### {msg_date}", ""])
    return msg_date


def _render_message(
    lines: list[str], msg: dict, room_name: str, sanitized: str,
    attachment_map: dict[str, list[str]], my_id: str,
    parent_date: str | None = None, participants: dict[str, dict] | None = None,
) -> None:
    if msg.get("personId") == my_id:
        sender = "You"
    elif participants and msg.get("personId") in participants:
        sender = participants[msg["personId"]]["name"]
    else:
        sender = msg.get("personEmail", room_name)

    if parent_date:
        reply_date = format_date(msg["created"])
        timestamp = format_timestamp(msg["created"]) if reply_date == parent_date else f"{reply_date} {format_timestamp(msg['created'])}"
    else:
        timestamp = format_timestamp(msg["created"])

    text = _get_message_text(msg)
    edited = " _(edited)_" if msg.get("updated") and msg["updated"] != msg["created"] else ""
    orphan = " *(thread reply)*" if msg.get("parentId") and not parent_date else ""

    lines.append(f"**{sender}** _{timestamp}_{edited}{orphan}")
    if text:
        lines.append(text)

    for local_file in attachment_map.get(msg["id"], []):
        encoded_path = f"{quote(sanitized, safe='')}/{quote(local_file, safe='')}"
        if local_file.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp")):
            lines.append(f"![{local_file}]({encoded_path})")
        else:
            lines.append(f"[{local_file}]({encoded_path})")
    if msg.get("files") and not attachment_map.get(msg["id"]):
        lines.append("[Attachment unavailable]")

    lines.append("")


# --- Index generation (shared) ---


def _render_index_lines(rows: list[dict], label: str, has_teams: bool) -> str:
    """Render index markdown from row data. Used by both generate_index and rebuild_index."""
    now = format_datetime_local()
    lines = [f"# Webex {label} Export", "", f"> Exported on {now}. {len(rows)} {label.lower()}.", ""]

    if has_teams:
        lines.extend(["| Space | Team | Messages | Last Message |", "|-------|------|----------|--------------|"])
        for r in rows:
            link = f"[{r['name']}]({r['link_path']}.md)"
            team = r.get("team_dir", "").replace("_", " ") or "—"
            lines.append(f"| {link} | {team} | {r['message_count']} | {r['last_message_date']} |")
    else:
        lines.extend(["| Chat | Messages | Last Message |", "|------|----------|--------------|"])
        for r in rows:
            link = f"[{r['name']}]({r['link_path']}.md)"
            lines.append(f"| {link} | {r['message_count']} | {r['last_message_date']} |")

    lines.append("")
    return "\n".join(lines)


def _parse_index(index_path: str, has_teams: bool) -> dict[str, dict]:
    """Parse existing index.md rows into a dict keyed by link_path."""
    existing: dict[str, dict] = {}
    if not os.path.exists(index_path):
        return existing
    with open(index_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line.startswith("| ["):
                continue
            parts = [p.strip() for p in line.split("|")[1:-1]]
            if len(parts) >= 3:
                link_match = re.match(r"\[(.+?)\]\((.+?)\.md\)", parts[0])
                if link_match:
                    link_path = link_match.group(2)
                    col_offset = 1 if has_teams else 0
                    try:
                        count = int(parts[1 + col_offset])
                    except (ValueError, IndexError):
                        count = 0
                    last_date = parts[2 + col_offset] if len(parts) > 2 + col_offset else ""
                    existing[link_path] = {
                        "name": link_match.group(1),
                        "link_path": link_path,
                        "message_count": count,
                        "last_message_date": last_date,
                        "team_dir": "",
                    }
    return existing


# --- Helpers ---


def _get_message_text(msg: dict) -> str:
    """Extract message text with markdown > html > text fallback."""
    if msg.get("markdown"):
        return msg["markdown"].strip()
    if msg.get("html"):
        return html_to_markdown(msg["html"]).strip()
    return (msg.get("text") or "").strip()


def _extract_thread_title(msg: dict) -> str:
    """Extract a sanitized, truncated title for a thread heading."""
    raw = _get_message_text(msg).replace("\n", " ")
    title = raw[:30]
    if len(raw) > 30:
        title += "..."
    return title.replace('"', "'").lstrip("#")


def _extract_participants(messages: list[dict], my_id: str) -> dict[str, dict]:
    """Extract unique participants from messages."""
    participants: dict[str, dict] = {}
    for msg in messages:
        pid = msg.get("personId")
        if not pid or pid == my_id or pid in participants:
            continue
        email = msg.get("personEmail", "")
        participants[pid] = {
            "name": email.split("@")[0] if email else "Unknown",
            "email": email,
        }
    return participants


def rebuild_index(base_dir: str, subdir: str, is_space: bool = False) -> str | None:
    """Rebuild an index file from .export-state.json files found on disk."""
    data_dir = os.path.join(base_dir, subdir)
    if not os.path.isdir(data_dir):
        return None

    rows: list[dict] = []
    has_teams = False

    for root, dirs, files in os.walk(data_dir):
        if STATE_FILE not in files:
            continue
        state = _load_json(os.path.join(root, STATE_FILE))
        if not state:
            continue

        sanitized = os.path.basename(root)
        rel = os.path.relpath(root, data_dir)
        parts = rel.split(os.sep)
        team_dir = parts[0] if len(parts) >= 2 else ""
        if team_dir:
            has_teams = True

        rows.append({
            "name": sanitized.replace("_", " "),
            "link_path": f"{subdir}/{rel}",
            "message_count": state.get("message_count", 0),
            "last_message_date": format_date(state["last_message_created"]) if state.get("last_message_created") else "?",
            "team_dir": team_dir,
        })

    if not rows:
        return None

    rows.sort(key=lambda r: r["message_count"], reverse=True)
    label = "Spaces" if is_space else "Chats"
    content = _render_index_lines(rows, label, has_teams)

    index_path = os.path.join(base_dir, f"{subdir}_index.md")
    with open(index_path, "w", encoding="utf-8") as f:
        f.write(content)
    return index_path


def rebuild_markdown(base_dir: str, subdir: str, is_space: bool = False,
                     select: tuple[str, ...] = (), quiet: bool = False) -> int:
    """Rebuild markdown files from JSON exports on disk."""
    data_dir = os.path.join(base_dir, subdir)
    if not os.path.isdir(data_dir):
        return 0

    json_files = []
    for root, dirs, files in os.walk(data_dir):
        for f in files:
            if f.endswith(".json") and not f.startswith("."):
                # Only export JSONs — must have a matching .md file or attachment folder
                base_name = f.removesuffix(".json")
                has_md = f"{base_name}.md" in files
                has_dir = base_name in dirs
                if has_md or has_dir:
                    json_files.append((root, f))

    if not json_files:
        return 0

    if select:
        filters = [s.lower() for s in select]
        json_files = [(root, f) for root, f in json_files
                      if any(s in f.lower() for s in filters)]

    rebuilt = 0
    for root, filename in sorted(json_files):
        json_path = os.path.join(root, filename)
        messages = _load_json(json_path)
        if not messages or not isinstance(messages, list):
            continue

        sanitized = filename.removesuffix(".json")
        md_path = os.path.join(root, f"{sanitized}.md")
        att_dir = os.path.join(root, sanitized)

        room_name = sanitized.replace("_", " ")
        deactivated = False
        my_id = ""

        # Read existing markdown once for metadata recovery
        md_content = ""
        if os.path.exists(md_path):
            with open(md_path, encoding="utf-8") as f:
                md_content = f.read()
            first_line = md_content.split("\n", 1)[0].strip()
            if "*(deactivated account)*" in first_line:
                deactivated = True
            if first_line.startswith("# Chat with "):
                room_name = first_line.removeprefix("# Chat with ").replace(" *(deactivated account)*", "")
            elif first_line.startswith("# Space: "):
                room_name = first_line.removeprefix("# Space: ")

            # Detect my_id by matching "**You**" with timestamps
            for msg in messages:
                ts = format_timestamp(msg["created"])
                if f"**You** _{ts}_" in md_content:
                    my_id = msg.get("personId", "")
                    break

        # Build attachment map from file-map
        file_map = _load_json(os.path.join(att_dir, ".file-map.json"), {})
        attachment_map: dict[str, list[str]] = {}
        for msg in messages:
            for file_url in msg.get("files", []):
                local_name = file_map.get(file_url)
                if local_name:
                    attachment_map.setdefault(msg["id"], []).append(local_name)

        participants = _extract_participants(messages, my_id)
        if not is_space and len(participants) == 1:
            pid = next(iter(participants))
            participants[pid]["name"] = room_name

        markdown = render_markdown(
            messages, room_name, sanitized, attachment_map,
            my_id, is_space, participants, deactivated,
        )
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(markdown)

        set_file_dates(md_path, messages[-1]["created"])

        if not quiet:
            print(f"  Rebuilt: {md_path}")
        rebuilt += 1

    return rebuilt


def load_state(chat_dir: str) -> dict | None:
    return _load_json(os.path.join(chat_dir, STATE_FILE))


def _save_state(chat_dir: str, state: dict) -> None:
    _save_json(os.path.join(chat_dir, STATE_FILE), state)


def _load_json(path: str, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _save_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
