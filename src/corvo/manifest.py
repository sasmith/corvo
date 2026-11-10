"""The lesson manifest: one file listing a course's rendered lessons.

`out/manifest.json` is updated whenever a lesson is rendered. The feed is built
from it, so it needs no directory scan and works when the lessons themselves
live in S3. A lesson directory rendered before the manifest existed is picked up
the first time the manifest is read.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

MANIFEST = "manifest.json"
ENTRY_KEYS = (
    "id",
    "title",
    "setting",
    "lang",
    "dialect",
    "duration_s",
    "chapters",
    "rendered_at",
    "version",
)


def version(e: dict[str, Any]) -> int:
    """A lesson's version: 1, or more once it has been replaced (replace.py)."""
    return int(e.get("version") or 1)


def file_stem(e: dict[str, Any]) -> str:
    """The name of a lesson's published files (<stem>.mp3, .pdf, .apkg, .txt) and of its
    episode GUID: the lesson id, with "-v<n>" from its second version on. A replaced
    lesson gets new names, so the CDN (which keeps episodes for days) and podcast apps
    (which never fetch an episode twice) see a new one."""
    n = version(e)
    return e["id"] if n <= 1 else f"{e['id']}-v{n}"


def entry(meta: dict[str, Any], lesson_dir: Path) -> dict[str, Any]:
    """Manifest entry for one rendered lesson: its metadata and every file it has, with
    sizes (the feed's enclosure length). Files left from an earlier render count too."""
    files = {
        p.name: p.stat().st_size
        for p in sorted(lesson_dir.iterdir())
        if p.is_file() and p.name != "meta.json"
    }
    return {**{k: meta[k] for k in ENTRY_KEYS if k in meta}, "files": files}


def _scan(out_dir: Path) -> list[dict[str, Any]]:
    entries = []
    for meta_path in sorted(out_dir.glob("*/meta.json")):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        entries.append(entry(meta, meta_path.parent))
    return entries


def load(out_dir: Path) -> list[dict[str, Any]]:
    """Entries sorted by lesson id. Builds (and saves) the manifest if there isn't one."""
    path = out_dir / MANIFEST
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))["lessons"]
    entries = _scan(out_dir) if out_dir.exists() else []
    if entries:
        save(out_dir, entries)
    return entries


def save(out_dir: Path, entries: list[dict[str, Any]]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / MANIFEST
    tmp = path.with_name(MANIFEST + ".tmp")
    body = {"lessons": sorted(entries, key=lambda e: e["id"])}
    tmp.write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return path


def upsert(out_dir: Path, new: dict[str, Any]) -> Path:
    entries = [e for e in load(out_dir) if e["id"] != new["id"]]
    return save(out_dir, [*entries, new])
