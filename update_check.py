"""Optional check whether a newer CamSend release exists on GitHub.

Only a notice is shown; nothing is downloaded or installed automatically. The
binaries are not code-signed, so an automatic self-update would be an easy way to
push foreign software onto users' PCs.
"""

from __future__ import annotations

import json
import re
import urllib.request

from camsend_version import VERSION

LATEST_RELEASE_API = "https://api.github.com/repos/Peyman0117/CamSend/releases/latest"
# Only links into this project's releases are ever opened from the notice.
RELEASES_PAGE_PREFIX = "https://github.com/Peyman0117/CamSend/releases/"
MAX_RESPONSE_BYTES = 512 * 1024
_VERSION_PATTERN = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def parse_version(value) -> tuple[int, int, int] | None:
    if not isinstance(value, str):
        return None
    match = _VERSION_PATTERN.match(value.strip())
    return tuple(int(part) for part in match.groups()) if match else None


def fetch_newer_release(current: str = VERSION, timeout: float = 5.0) -> tuple[str, str] | None:
    """Return (version, release page URL) if GitHub has a newer stable release.

    "releases/latest" never returns drafts or pre-releases. Any failure returns
    None: CamSend works offline by design, so no network means no notice, not an
    error. Unauthenticated requests are limited to 60 per hour and IP, far above
    one check per app start.
    """
    current_version = parse_version(current)
    request = urllib.request.Request(LATEST_RELEASE_API, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"CamSend/{current}",  # GitHub's API rejects requests without one
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read(MAX_RESPONSE_BYTES))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    latest = parse_version(data.get("tag_name"))
    url = data.get("html_url")
    if latest is None or current_version is None or not isinstance(url, str) or not url.startswith(RELEASES_PAGE_PREFIX):
        return None
    if latest <= current_version:
        return None
    return ".".join(str(part) for part in latest), url
