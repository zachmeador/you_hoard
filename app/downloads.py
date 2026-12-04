"""The download job: fetch one video into the library with its sidecars."""

import asyncio
import shutil
import threading
from typing import Any

from app import layout
from app.db import fetch_one, loads, now
from app.jobs import JobRunner, Progress
from app.library import archive_facts, record_archived, save_video_info, write_info_json
from app.options import resolve_options
from app.youtube import Cancelled, DownloadRequest, Unavailable


async def job_options(runner: JobRunner, job: dict[str, Any]) -> dict[str, Any]:
    """What a download, or the extras job that follows it, is to fetch: the job's own options over
    those of the subscription it came through, over the library's settings."""
    subscription = None
    if job["via_subscription_id"]:
        subscription = await runner.db.fetch_one(
            "SELECT * FROM subscriptions WHERE id = ?", (job["via_subscription_id"],)
        )
    return resolve_options(loads(job["options"]) or {}, subscription, await runner.settings.all())


async def run_download(
    runner: JobRunner, job: dict[str, Any], cancel: threading.Event
) -> dict[str, Any]:
    db = runner.db
    video = await db.fetch_one("SELECT * FROM videos WHERE id = ?", (job["video_id"],))
    if video["media_path"]:
        return {"skipped": "Already archived"}
    options = await job_options(runner, job)

    youtube_id = video["youtube_id"]
    request = DownloadRequest(
        youtube_id=youtube_id,
        workdir=layout.incomplete_dir(youtube_id),
        quality=options["quality"],
        subtitle_languages=options["subtitle_languages"],
        comments=options["download_comments"],
        auto_captions=options["auto_captions"],
        audio_languages=options["audio_languages"],
        live_chat=options["live_chat"],
        sponsorblock=options["sponsorblock"],
    )
    progress = runner.progress.setdefault(job["id"], Progress())
    try:
        info = await runner.youtube.download(request, progress.update, cancel)
    except Cancelled:
        if not runner.stopping:
            await asyncio.to_thread(shutil.rmtree, request.workdir, True)
        raise
    except Unavailable:
        await db.execute(
            "UPDATE videos SET unavailable_at = coalesce(unavailable_at, ?) WHERE id = ?",
            (now(), video["id"]),
        )
        raise

    progress.update({"status": "processing"})
    facts = archive_facts(info)
    own = info.setdefault("_youhoard", {})
    # The gate has dealt with the refusal and the chat; none of them belongs in the sidecar, which
    # keeps what the file holds. An extras job fetches what is missing.
    own.pop("chat_saved", None)
    refused = own.pop("refused", None)
    extras_missing = own.pop("extras_missing", False)
    own["audio_languages"] = facts["audio_languages"]
    own["acodec"] = facts["acodec"]
    async with db.transaction() as conn:
        await save_video_info(conn, info)
        channel = await fetch_one(
            conn,
            "SELECT c.youtube_id, c.name FROM videos v JOIN channels c ON c.id = v.channel_id "
            "WHERE v.id = ?",
            (video["id"],),
        )
        refreshed = await fetch_one(conn, "SELECT * FROM videos WHERE id = ?", (video["id"],))

    def place() -> tuple[str, int]:
        write_info_json(request.workdir / "media.info.json", info)
        directory = layout.channel_dir(
            channel["youtube_id"] if channel else "unknown", channel["name"] if channel else None
        )
        existing = layout.existing_media(directory, youtube_id)
        basename = (
            existing.stem
            if existing
            else layout.video_basename(youtube_id, refreshed["title"], refreshed["published_at"])
        )
        media = layout.place_download(request.workdir, directory, basename)
        return layout.relative(media), media.stat().st_size

    media_path, size = await asyncio.to_thread(place)
    extras_job = None
    async with db.transaction() as conn:
        await record_archived(
            conn,
            video["id"],
            media_path,
            size,
            info.get("width"),
            info.get("height"),
            facts=facts,
        )
        await conn.execute("UPDATE videos SET unavailable_at = NULL WHERE id = ?", (video["id"],))
        if extras_missing:
            extras_job = await runner.enqueue(
                "extras",
                video_id=video["id"],
                origin=job["origin"],
                actor="app",
                via_subscription_id=job["via_subscription_id"],
                options=loads(job["options"]) or {},
                conn=conn,
            )
    result: dict[str, Any] = {
        "media_path": media_path,
        "media_size": size,
        "height": info.get("height"),
    }
    if refused:
        result["refused"] = refused
    if extras_job:
        result["extras_job"] = extras_job
    return result
