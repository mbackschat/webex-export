import os
import re
import time
from typing import Generator
from urllib.parse import unquote_plus

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .utils import parse_link_header

BASE_URL = "https://webexapis.com/v1"
REQUEST_DELAY = 0.5  # seconds between API calls (conservative rate limiting)
MAX_MESSAGES = 500_000  # safety cap to prevent unbounded memory usage


class WebexClient:
    def __init__(self, token: str, quiet: bool = False):
        self.quiet = quiet
        self._person_cache: dict[str, dict | None] = {}
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"

        retry = Retry(
            total=5,
            backoff_factor=2,
            status_forcelist=[429, 500, 502, 503, 504],
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)

    def _get(self, url: str, params: dict | None = None) -> requests.Response:
        time.sleep(REQUEST_DELAY)
        resp = self.session.get(url, params=params, timeout=30)
        resp.raise_for_status()
        return resp

    def get_me(self) -> dict:
        """Get the authenticated user's identity."""
        resp = self._get(f"{BASE_URL}/people/me")
        data = resp.json()
        return {"id": data["id"], "displayName": data["displayName"]}

    def list_rooms(self, room_type: str = "direct") -> Generator[dict, None, None]:
        """Yield all rooms of given type ('direct' or 'group'), paginated."""
        url = f"{BASE_URL}/rooms"
        params = {"type": room_type, "max": 1000, "sortBy": "lastactivity"}

        while url:
            resp = self._get(url, params=params)
            data = resp.json()
            for room in data.get("items", []):
                yield room

            links = parse_link_header(resp.headers.get("Link", ""))
            url = links.get("next")
            params = None

    def get_team(self, team_id: str) -> dict | None:
        """Get a team's name by ID."""
        try:
            resp = self._get(f"{BASE_URL}/teams/{team_id}")
            return resp.json()
        except Exception:
            return None

    def get_person(self, person_id: str) -> dict | None:
        """Get a person's display name and email by ID. Results are cached."""
        if person_id in self._person_cache:
            return self._person_cache[person_id]
        try:
            resp = self._get(f"{BASE_URL}/people/{person_id}")
            data = resp.json()
            result = {"displayName": data.get("displayName", ""), "email": data.get("emails", [""])[0]}
        except Exception:
            result = None
        self._person_cache[person_id] = result
        return result

    def list_messages(self, room_id: str) -> list[dict]:
        """Fetch all messages for a room, returned in chronological order (oldest first)."""
        all_messages = []
        url = f"{BASE_URL}/messages"
        params = {"roomId": room_id, "max": 1000}

        while url:
            resp = self._get(url, params=params)
            data = resp.json()
            items = data.get("items", [])

            if not items:
                break

            all_messages.extend(items)

            if len(all_messages) >= MAX_MESSAGES:
                if not self.quiet:
                    print(f"    Warning: message limit reached ({MAX_MESSAGES}), export may be incomplete.")
                break

            if not self.quiet:
                print(f"    {len(all_messages)} messages loaded...", end="\r", flush=True)

            links = parse_link_header(resp.headers.get("Link", ""))
            url = links.get("next")
            params = None

        all_messages.reverse()
        return all_messages

    def resolve_filename(self, file_url: str) -> str | None:
        """HEAD request to get filename without downloading the body."""
        try:
            time.sleep(REQUEST_DELAY)
            resp = self.session.head(file_url, timeout=30, allow_redirects=True)
            if resp.status_code == 423:
                return None
            resp.raise_for_status()
            return _filename_from_headers(resp.headers)
        except requests.RequestException:
            return None

    def download_file(self, file_url: str, dest_dir: str, expected_filename: str | None = None) -> tuple[str | None, bool]:
        """Download a file attachment. Returns (local_filename, was_downloaded)."""
        try:
            time.sleep(REQUEST_DELAY)
            resp = self.session.get(file_url, stream=True, timeout=120)

            if resp.status_code == 423:
                print(f"  Warning: File under malware scan, skipped: {file_url}")
                return None, False

            resp.raise_for_status()

            filename = expected_filename or _filename_from_headers(resp.headers)
            filepath = os.path.join(dest_dir, filename)

            # If expected_filename was given and exists, this exact URL was already downloaded
            if expected_filename and os.path.exists(filepath):
                resp.close()
                return filename, False

            # Find a unique filename (handle collisions like attachment.gif, attachment_1.gif, ...)
            base, ext = os.path.splitext(filepath)
            counter = 1
            while os.path.exists(filepath):
                filepath = f"{base}_{counter}{ext}"
                counter += 1

            with open(filepath, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    f.write(chunk)

            return os.path.basename(filepath), True

        except requests.RequestException as e:
            print(f"  Warning: File download failed: {e}")
            return None, False


def _filename_from_headers(headers: dict) -> str:
    """Extract filename from response headers (Content-Disposition or Content-Type fallback)."""
    cd = headers.get("Content-Disposition", "")
    if cd:
        name = None
        # Try filename*= (RFC 5987) first, then filename=
        match = re.search(r"filename\*=(?:UTF-8''|utf-8'')(.+?)(?:;|$)", cd)
        if match:
            name = unquote_plus(match.group(1).strip())
        else:
            match = re.search(r'filename="?([^";]+)"?', cd)
            if match:
                name = unquote_plus(match.group(1).strip())
        if name:
            # Prevent path traversal: strip directory components
            name = os.path.basename(name)
            name = name.replace("..", "")
            if name:
                return name

    # Fallback: derive from Content-Type
    ct = headers.get("Content-Type", "application/octet-stream").split(";")[0].strip().lower()
    ext = _EXT_MAP.get(ct, ".bin")
    return f"attachment{ext}"


_EXT_MAP = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "application/zip": ".zip",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "video/mp4": ".mp4",
    "audio/mpeg": ".mp3",
}
