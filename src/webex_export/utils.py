import os
import re
import subprocess
from datetime import datetime
from html.parser import HTMLParser


def sanitize_filename(name: str) -> str:
    """Replace spaces with underscores, remove unsafe chars, truncate."""
    name = name.strip()
    name = re.sub(r"[^\w\s\-.]", "", name)
    name = re.sub(r"\s+", "_", name)
    name = name[:100]
    return name or "unnamed"


def parse_link_header(header: str) -> dict[str, str]:
    """Parse RFC 5988 Link header into {rel: url} dict."""
    links = {}
    if not header:
        return links
    for part in header.split(","):
        match = re.match(r'\s*<([^>]+)>\s*;\s*rel="([^"]+)"', part.strip())
        if match:
            links[match.group(2)] = match.group(1)
    return links


def parse_iso(iso_str: str) -> datetime:
    """Parse ISO 8601 UTC timestamp to timezone-aware local datetime."""
    return datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone()


def format_timestamp(iso_str: str) -> str:
    """Parse ISO 8601 UTC timestamp, convert to local time, return HH:MM."""
    return parse_iso(iso_str).strftime("%H:%M")


def format_date(iso_str: str) -> str:
    """Return YYYY-MM-DD from ISO timestamp."""
    return parse_iso(iso_str).strftime("%Y-%m-%d")


def format_datetime_local(fmt: str = "%Y-%m-%d %H:%M") -> str:
    """Return current local datetime formatted."""
    return datetime.now().strftime(fmt)


def set_file_dates(filepath: str, iso_str: str) -> None:
    """Set file timestamps: creation date = message time, modification date = now (download time).

    Creation date (birth time) is set via SetFile on macOS.
    Modification date is left as-is (current time = when the file was exported).
    Access time is set to message time for tools that use atime.
    """
    # mtime is already "now" (file was just written) = export/download time
    # Only set creation date to message time via SetFile on macOS

    # macOS: set creation date to message time via SetFile
    try:
        setfile_date = parse_iso(iso_str).strftime("%m/%d/%Y %H:%M:%S")
        subprocess.run(
            ["SetFile", "-d", setfile_date, filepath],
            capture_output=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


class _HTMLToMarkdown(HTMLParser):
    """Lightweight HTML-to-Markdown converter for Webex message HTML."""

    def __init__(self):
        super().__init__()
        self._parts: list[str] = []
        self._list_stack: list[str] = []
        self._ol_counter: list[int] = []
        self._href: str | None = None
        self._link_text: list[str] = []
        self._in_link = False
        self._in_pre = False
        self._in_code = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = dict(attrs)
        if tag in ("b", "strong"):
            self._parts.append("**")
        elif tag in ("i", "em"):
            self._parts.append("*")
        elif tag == "code" and not self._in_pre:
            self._in_code = True
            self._parts.append("`")
        elif tag == "pre":
            self._in_pre = True
            self._parts.append("\n```\n")
        elif tag == "br":
            self._parts.append("\n")
        elif tag == "p":
            if self._parts and not self._parts[-1].endswith("\n\n"):
                self._parts.append("\n\n")
        elif tag == "ul":
            self._list_stack.append("ul")
            if self._parts and not self._parts[-1].endswith("\n"):
                self._parts.append("\n")
        elif tag == "ol":
            self._list_stack.append("ol")
            self._ol_counter.append(0)
            if self._parts and not self._parts[-1].endswith("\n"):
                self._parts.append("\n")
        elif tag == "li":
            indent = "  " * max(0, len(self._list_stack) - 1)
            if self._list_stack and self._list_stack[-1] == "ol":
                self._ol_counter[-1] += 1
                self._parts.append(f"{indent}{self._ol_counter[-1]}. ")
            else:
                self._parts.append(f"{indent}- ")
        elif tag == "a":
            self._in_link = True
            self._href = attrs_dict.get("href")
            self._link_text = []
        elif tag == "blockquote":
            if self._parts and not self._parts[-1].endswith("\n"):
                self._parts.append("\n")
            self._parts.append("> ")
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(tag[1])
            if self._parts and not self._parts[-1].endswith("\n"):
                self._parts.append("\n")
            self._parts.append("#" * level + " ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("b", "strong"):
            self._parts.append("**")
        elif tag in ("i", "em"):
            self._parts.append("*")
        elif tag == "code" and not self._in_pre:
            self._in_code = False
            self._parts.append("`")
        elif tag == "pre":
            self._in_pre = False
            self._parts.append("\n```\n")
        elif tag == "ul":
            if self._list_stack:
                self._list_stack.pop()
            self._parts.append("\n")
        elif tag == "ol":
            if self._list_stack:
                self._list_stack.pop()
            if self._ol_counter:
                self._ol_counter.pop()
            self._parts.append("\n")
        elif tag == "li":
            if not self._parts[-1].endswith("\n"):
                self._parts.append("\n")
        elif tag == "a":
            text = "".join(self._link_text)
            if self._href and self._href != text:
                self._parts.append(f"[{text}]({self._href})")
            else:
                self._parts.append(text)
            self._in_link = False
            self._href = None
        elif tag == "p":
            if self._parts and not self._parts[-1].endswith("\n"):
                self._parts.append("\n\n")
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append("\n")
        elif tag == "blockquote":
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._link_text.append(data)
        else:
            self._parts.append(data)

    def get_markdown(self) -> str:
        result = "".join(self._parts)
        result = re.sub(r"\n{3,}", "\n\n", result)
        return result.strip()


def html_to_markdown(html: str) -> str:
    """Convert Webex HTML message content to Markdown."""
    parser = _HTMLToMarkdown()
    parser.feed(html)
    return parser.get_markdown()
