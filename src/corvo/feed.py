"""Build a static podcast site (RSS + MP3 + PDF) from rendered lessons.

Upload the resulting directory to any static host under a hard-to-guess path
(e.g. `aws s3 sync site/ s3://bucket/<random>/` or `rclone sync`), then
subscribe to <public url>/feed.xml in a podcast app.

Episodes come from the course's lesson manifest (manifest.py), so the feed XML
itself needs only the manifest, not the lesson files.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from . import manifest
from .config import FeedConfig

# Show artwork (itunes:image): Apple wants a 1400-3000 px square RGB image. It is copied
# next to feed.xml, so each copy of the feed serves its own (scripts/make_icons.py).
ARTWORK = Path(__file__).resolve().parent / "data" / "web" / "icons" / "artwork-1400.png"
ARTWORK_NAME = "artwork.png"


def site_link(base: str) -> str:
    """The channel's and episodes' <link>: the home page of the host serving the feed."""
    u = urlsplit(base)
    return f"{u.scheme}://{u.netloc}/"


def _hms(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600:d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def episodes(out_dir: Path) -> list[dict[str, Any]]:
    """Manifest entries that have audio, in lesson-id order."""
    return [e for e in manifest.load(out_dir) if "lesson.mp3" in e.get("files", {})]


def feed_xml(
    entries: list[dict[str, Any]], cfg: FeedConfig, base: str, new_feed_url: str | None = None
) -> str:
    """The RSS. `new_feed_url`: where this feed moved (itunes:new-feed-url), for a copy
    left at an old URL (FeedConfig.mirrors)."""
    link = site_link(base)
    items: list[str] = []
    lessons = 0  # regular lessons so far: their episode numbers
    for meta in entries:
        lid = meta["id"]
        stem = manifest.file_stem(meta)  # a replaced lesson's files and GUID are new
        files = meta.get("files", {})
        links = []
        for ext in ("pdf", "apkg"):
            if f"lesson.{ext}" in files:
                label = "PDF companion" if ext == "pdf" else "Anki deck"
                links.append(f'<a href="{base}/{stem}.{ext}">{label}</a>')
        chapters = "".join(
            f"<li>{_hms(c['start_s'])} {escape(c['title'])}</li>" for c in meta.get("chapters", [])
        )
        desc = f"<p>{escape(meta.get('setting', ''))}</p><p>{' · '.join(links)}</p>"
        if chapters:
            desc += f"<ul>{chapters}</ul>"
        pub = datetime.fromisoformat(meta.get("rendered_at", datetime.now(UTC).isoformat()))
        if manifest.is_extra(meta):
            # Extra listening (extras.py): a bonus episode, outside the lessons' numbering.
            title = f"Extra: {escape(meta['title'])}"
            numbering = "      <itunes:episodeType>bonus</itunes:episodeType>\n"
        else:
            lessons += 1
            title = f"{escape(lid)}: {escape(meta['title'])}"
            numbering = f"      <itunes:episode>{lessons}</itunes:episode>\n"
        items.append(
            "    <item>\n"
            f"      <title>{title}</title>\n"
            f"      <link>{escape(link)}</link>\n"
            f'      <guid isPermaLink="false">{escape(cfg.guid_prefix)}-{escape(stem)}</guid>\n'
            f"      <pubDate>{format_datetime(pub)}</pubDate>\n"
            f"      <description><![CDATA[{desc}]]></description>\n"
            f'      <enclosure url="{base}/{stem}.mp3" length="{files["lesson.mp3"]}" '
            'type="audio/mpeg"/>\n'
            f"      <itunes:duration>{_hms(meta['duration_s'])}</itunes:duration>\n"
            f"{numbering}"
            "    </item>"
        )
    now = format_datetime(datetime.now(UTC))
    moved = (
        f"    <itunes:new-feed-url>{escape(new_feed_url)}</itunes:new-feed-url>\n"
        if new_feed_url
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">\n'
        "  <channel>\n"
        f"    <title>{escape(cfg.title)}</title>\n"
        f"    <link>{escape(link)}</link>\n"
        f"    <description>{escape(cfg.description)}</description>\n"
        "    <language>en</language>\n"
        f"    <lastBuildDate>{now}</lastBuildDate>\n"
        f"{moved}"
        f"    <itunes:author>{escape(cfg.author or 'Corvo')}</itunes:author>\n"
        f'    <itunes:image href="{escape(base)}/{ARTWORK_NAME}"/>\n'
        "    <itunes:block>Yes</itunes:block>\n"
        # Required by Apple's feed checks (validators flag their absence); harmless here.
        "    <itunes:explicit>false</itunes:explicit>\n"
        '    <itunes:category text="Education">'
        '<itunes:category text="Language Learning"/></itunes:category>\n'
        "    <itunes:type>serial</itunes:type>\n" + "\n".join(items) + "\n  </channel>\n</rss>\n"
    )


def build_feed(
    out_dir: Path, site_dir: Path, cfg: FeedConfig, base: str, new_feed_url: str | None = None
) -> Path:
    """`base` is the public URL the site is served from (see FeedConfig.public_url)."""
    site_dir.mkdir(parents=True, exist_ok=True)
    entries = [e for e in episodes(out_dir) if (out_dir / e["id"] / "lesson.mp3").exists()]
    for meta in entries:
        stem, lesson_dir = manifest.file_stem(meta), out_dir / meta["id"]
        for name, ext in (("lesson.mp3", "mp3"), ("lesson.pdf", "pdf"), ("lesson.apkg", "apkg")):
            if name in meta["files"] and (lesson_dir / name).exists():
                shutil.copy2(lesson_dir / name, site_dir / f"{stem}.{ext}")
        if (lesson_dir / "transcript.txt").exists():
            shutil.copy2(lesson_dir / "transcript.txt", site_dir / f"{stem}.txt")
    shutil.copy2(ARTWORK, site_dir / ARTWORK_NAME)
    feed = site_dir / "feed.xml"
    feed.write_text(feed_xml(entries, cfg, base, new_feed_url), encoding="utf-8")
    return feed
