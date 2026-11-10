"""Upload the podcast site (feed.xml, MP3s, PDFs, decks) to S3 or an S3-compatible store.

Only files whose content changed are uploaded (compared by MD5 against the
object's ETag), and feed.xml goes last so podcast apps never see an episode
before its audio exists.
"""

from __future__ import annotations

import hashlib
import mimetypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import manifest
from .config import FeedConfig
from .feed import ARTWORK, ARTWORK_NAME, build_feed, feed_xml

CONTENT_TYPES = {
    ".mp3": "audio/mpeg",
    ".xml": "application/rss+xml; charset=utf-8",
    ".pdf": "application/pdf",
    ".apkg": "application/octet-stream",
    ".txt": "text/plain; charset=utf-8",
    ".json": "application/json",
    ".png": "image/png",
}


class PublishError(RuntimeError):
    pass


@dataclass
class PublishResult:
    feed_url: str
    uploaded: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    mirrors: list[str] = field(default_factory=list)  # the copies' feed URLs (FeedConfig.mirrors)


def _client(cfg: FeedConfig) -> Any:
    try:
        import boto3
    except ImportError:
        raise PublishError("Install the aws extra: uv sync --extra aws") from None
    return boto3.client("s3", endpoint_url=cfg.endpoint_url, region_name=cfg.region)


def _mirror_client(main: FeedConfig, mirror: FeedConfig, client: Any | None) -> Any:
    """The given client serves a mirror on the same endpoint; else one of its own."""
    if client is not None and mirror.endpoint_url == main.endpoint_url:
        return client
    return _client(mirror)


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def publish(out_dir: Path, cfg: FeedConfig, client: Any | None = None) -> PublishResult:
    """Sync the site to the feed's bucket, then to each mirror (FeedConfig.mirrors)."""
    result = _publish_site(out_dir, cfg, client)
    for mcfg, m in cfg.mirror_configs():
        moved_to = result.feed_url if m.moved else None
        copy = _publish_site(out_dir, mcfg, _mirror_client(cfg, mcfg, client), moved_to)
        result.mirrors.append(copy.feed_url)
        result.uploaded += copy.uploaded
        result.unchanged += copy.unchanged
    return result


def _publish_site(
    out_dir: Path, cfg: FeedConfig, client: Any | None, new_feed_url: str | None = None
) -> PublishResult:
    if not cfg.bucket:
        raise PublishError("Set [feed] bucket and prefix in corvo.toml")
    s3 = client or _client(cfg)
    region = cfg.region
    if not (cfg.base_url or cfg.endpoint_url or region):
        # LocationConstraint is None for us-east-1. Needs s3:GetBucketLocation.
        region = s3.get_bucket_location(Bucket=cfg.bucket)["LocationConstraint"] or "us-east-1"
    base = cfg.public_url(region)
    feed = build_feed(out_dir, cfg.site_dir, cfg, base, new_feed_url)
    prefix = cfg.prefix.strip("/")

    remote: dict[str, str] = {}
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=cfg.bucket, Prefix=f"{prefix}/" if prefix else ""
    ):
        for obj in page.get("Contents", []):
            remote[obj["Key"]] = obj["ETag"].strip('"')

    result = PublishResult(feed_url=f"{base}/feed.xml")
    files = sorted(p for p in cfg.site_dir.iterdir() if p.is_file() and p != feed) + [feed]
    for path in files:
        key = f"{prefix}/{path.name}" if prefix else path.name
        if remote.get(key) == _md5(path):
            result.unchanged.append(key)
            continue
        content_type = CONTENT_TYPES.get(path.suffix) or (
            mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        )
        # put_object (not multipart) keeps the ETag equal to the MD5 for change detection.
        s3.put_object(Bucket=cfg.bucket, Key=key, Body=path.read_bytes(), ContentType=content_type)
        result.uploaded.append(key)
    return result


SITE_FILES = (("lesson.mp3", "mp3"), ("lesson.pdf", "pdf"), ("lesson.apkg", "apkg"))


def publish_lessons(
    lesson_dirs: list[Path],
    entries: list[dict[str, Any]],
    cfg: FeedConfig,
    client: Any | None = None,
) -> PublishResult:
    """Upload just these lessons' files, then feed.xml listing every manifest entry;
    the same again for each mirror (FeedConfig.mirrors).

    For runs where only the new lesson is on local disk (Lambda): the other
    episodes' files are already in the bucket, and the feed needs only the
    manifest. feed.xml goes last, as in `publish`.
    """
    result = _publish_lessons(lesson_dirs, entries, cfg, client)
    for mcfg, m in cfg.mirror_configs():
        moved_to = result.feed_url if m.moved else None
        s3 = _mirror_client(cfg, mcfg, client)
        copy = _publish_lessons(lesson_dirs, entries, mcfg, s3, moved_to)
        result.mirrors.append(copy.feed_url)
        result.uploaded += copy.uploaded
    return result


def _publish_lessons(
    lesson_dirs: list[Path],
    entries: list[dict[str, Any]],
    cfg: FeedConfig,
    client: Any | None,
    new_feed_url: str | None = None,
) -> PublishResult:
    if not cfg.bucket:
        raise PublishError("Set [feed] bucket and prefix")
    s3 = client or _client(cfg)
    base = cfg.public_url()
    prefix = cfg.prefix.strip("/")

    def put(name: str, body: bytes) -> str:
        key = f"{prefix}/{name}" if prefix else name
        suffix = Path(name).suffix
        s3.put_object(
            Bucket=cfg.bucket,
            Key=key,
            Body=body,
            ContentType=CONTENT_TYPES.get(suffix, "application/octet-stream"),
        )
        return key

    result = PublishResult(feed_url=f"{base}/feed.xml")
    by_id = {e["id"]: e for e in entries}
    for lesson_dir in lesson_dirs:
        lid = lesson_dir.name
        stem = manifest.file_stem(by_id.get(lid, {"id": lid}))  # "-v2": a replaced lesson
        for name, ext in (*SITE_FILES, ("transcript.txt", "txt")):
            if (lesson_dir / name).exists():
                result.uploaded.append(put(f"{stem}.{ext}", (lesson_dir / name).read_bytes()))
        clips = sorted((lesson_dir / "media").glob("*.mp3"))
        put_media(cfg, {p.name: p.read_bytes() for p in clips}, client=s3)
    result.uploaded.append(put(ARTWORK_NAME, ARTWORK.read_bytes()))
    with_audio = [e for e in entries if "lesson.mp3" in e.get("files", {})]
    result.uploaded.append(
        put("feed.xml", feed_xml(with_audio, cfg, base, new_feed_url).encode("utf-8"))
    )
    return result


def put_media(cfg: FeedConfig, files: dict[str, bytes], client: Any | None = None) -> int:
    """Publish review-card clips under `<prefix>/media/` (cards.py). Clip names are
    content hashes, so re-uploading one is harmless; the worker may only put and get in
    an extra feed's bucket (no listing), so nothing is checked first. Returns the count."""
    if not files:
        return 0
    if not cfg.bucket:
        raise PublishError("Set [feed] bucket and prefix")
    s3 = client or _client(cfg)
    prefix = cfg.prefix.strip("/")
    media = f"{prefix}/media/" if prefix else "media/"
    for name, body in sorted(files.items()):
        s3.put_object(Bucket=cfg.bucket, Key=media + name, Body=body, ContentType="audio/mpeg")
    return len(files)
