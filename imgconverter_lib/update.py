"""The optional check for a newer release on GitHub."""

from __future__ import annotations

import json

RELEASES_API = "https://api.github.com/repos/SysAdminDoc/ImgConverter/releases/latest"


def is_newer(tag: str, current_version: str) -> bool:
    """Whether release ``tag`` (with or without a leading v) is newer than ``current_version``."""
    tag = tag.lstrip("v")
    try:
        from packaging.version import Version
        return Version(tag) > Version(current_version)
    except Exception:
        try:
            return tuple(int(x) for x in tag.split(".")) > tuple(int(x) for x in current_version.split("."))
        except (ValueError, TypeError):
            return False


def newer_release(current_version: str, timeout: float = 3.0, url: str = RELEASES_API) -> str | None:
    """Return the latest GitHub release tag if newer than ``current_version``, else None.

    Best-effort: any network or parse error returns None. The caller decides
    how often to ask. Nothing but the request itself is sent.
    """
    try:
        import urllib.request
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/vnd.github+json",
                     "User-Agent": f"ImgConverter/{current_version}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        tag = (data.get("tag_name") or "").lstrip("v")
        return tag if tag and is_newer(tag, current_version) else None
    except Exception:
        return None
