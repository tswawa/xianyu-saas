"""Version-scoped release announcements; acknowledgements belong to the signed-in user."""
from __future__ import annotations

import json
from pathlib import Path

from version import local_release_notes, version_payload

CONTENT_FILE = Path(__file__).resolve().parents[1] / "frontend" / "assets" / "release-notice.json"


def release_notice_content():
    raw = CONTENT_FILE.read_bytes()
    if len(raw) > 64 * 1024:
        raise ValueError("release notice is too large")
    content = json.loads(raw.decode("utf-8"))
    if not isinstance(content, dict) or not isinstance(content.get("highlights"), list) or not isinstance(content.get("community"), dict):
        raise ValueError("invalid release notice")
    current = version_payload()["version"]
    highlights = content["highlights"] if content.get("version") == current else []
    community = {key: content['community'][key] for key in (
        'group_name', 'group_description', 'qq_group', 'author', 'github_url'
    ) if key in content['community']}
    return {"version": current, "product_name": content["product_name"],
            "highlights": highlights, "notes": local_release_notes() if not highlights else "",
            "community": community}


def release_notice_payload(db, user_id):
    content = release_notice_content()
    acknowledged_at = db.release_notice_acknowledged_at(user_id, content["version"])
    return {**content, "acknowledged": acknowledged_at is not None, "acknowledged_at": acknowledged_at}
