"""The gate every YouTube request passes through, so one bot check puts all of YouTube on hold."""

import asyncio
import logging
import math
import random
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from app import events, pace
from app.db import Database, dumps, from_timestamp, loads, parse_time
from app.events import Actor
from app.settings import Settings
from app.youtube import (
    Blocked,
    DownloadRequest,
    Extras,
    ExtrasHeld,
    Held,
    Listing,
    ProgressCallback,
    Source,
    YouTube,
    is_generic,
)

# What can put YouTube on hold: the event that records it, and how the record words it.
CAUSES = {
    "asked": ("youtube.held", None),
    "refused": ("youtube.refused", "YouTube refused a request"),
    "failures": ("youtube.failures", "Calls to YouTube keep failing"),
}
# The kinds of call whose failures are counted, each run on its own, as a hold names them.
CALLS = {
    "download": "downloads",
    "check": "checks",
    "lookup": "lookups",
    "extras": "subtitle fetches",
}


def stamp(timestamp: float) -> str:
    """A time as it is saved and reported: rounded up to the second, so the database never says a
    hold is over while the gate still keeps it."""
    return from_timestamp(math.ceil(timestamp))


def span(seconds: float) -> str:
    """A length of time in words, rounded to the largest unit it reaches: days, hours or minutes."""
    minutes = max(1, round(seconds / 60))
    if minutes >= 1440:
        count, unit = round(minutes / 1440), "day"
    elif minutes >= 60:
        count, unit = round(minutes / 60), "hour"
    else:
        count, unit = minutes, "minute"
    return f"{count} {unit}{'' if count == 1 else 's'}"


def rests_as(kind: str) -> str:
    """The kind whose rest a job of this kind keeps."""
    return pace.REST_WITH.get(kind, kind)


class YouTubeGate:
    """The YouTube adapter behind two holds. A refusal puts every call on hold for longer each
    time YouTube refuses in a row, and so does a run of failures nothing explains. The adapter asks
    before every request it sends YouTube, so a hold stops calls already under way too.

    Subtitles and live chat have a hold of their own, which a refused one starts: YouTube limits
    them first and for days, and the video itself still comes through. While it lasts, downloads
    leave them to their extras jobs, and those wait. Nothing else is held by it.

    It also keeps the pace between jobs: after one of a kind starts or finishes, no other of that
    kind, or of a kind that shares its rest (pace.REST_WITH), starts until the rest is over,
    however many workers there are.

    The holds, the counts and the rests are saved, so a restart keeps them all.
    """

    def __init__(self, youtube: YouTube, db: Database, settings: Settings) -> None:
        self._youtube = youtube
        self._db = db
        self._settings = settings
        # Epoch seconds the hold ends; 0 when there is none.
        self.held_until = 0.0
        # Refusals in a row; a completed download resets it.
        self.refusals = 0
        # What started the hold, one of CAUSES, and what was said at the time, if anything.
        self.cause: str | None = None
        self.reason: str | None = None
        # The same for subtitles and live chat: when their hold ends (0 when there is none), the
        # refusals of them in a row, and what YouTube said. A fetch that saves one resets the count.
        self.extras_held_until = 0.0
        self.extras_refusals = 0
        self.extras_reason: str | None = None
        # When the latest refusal came (monotonic); a call that began earlier proves nothing.
        self._refused_at = 0.0
        self._extras_refused_at = 0.0
        # What each kind of call in CALLS was about, for those that failed for no particular
        # reason since one of that kind went through.
        self.failures: dict[str, list[str]] = {}
        # When each kind of job may start again (monotonic).
        self._rest_until: dict[str, float] = {}
        self._lock = asyncio.Lock()
        # Held while the state is written, so an older state can't land over a newer one.
        self._saving = asyncio.Lock()
        youtube.before_call = self.check
        youtube.extras_held = lambda: self.extras_held

    @property
    def held(self) -> bool:
        return time.time() < self.held_until

    @property
    def hold_ends(self) -> str | None:
        """When the hold on YouTube ends, or None when there isn't one."""
        return stamp(self.held_until) if self.held else None

    @property
    def extras_held(self) -> bool:
        return time.time() < self.extras_held_until

    @property
    def extras_hold_ends(self) -> str | None:
        """When the hold on subtitles and live chat ends, or None when there isn't one."""
        return stamp(self.extras_held_until) if self.extras_held else None

    @property
    def status(self) -> dict[str, Any]:
        """What the API reports about the holds and the rest."""
        return {
            "youtube_held_until": self.hold_ends,
            "youtube_hold_cause": self.cause if self.held else None,
            "youtube_hold_reason": self.reason if self.held else None,
            "youtube_refusals": self.refusals,
            "extras_held_until": self.extras_hold_ends,
            "extras_hold_reason": self.extras_reason if self.extras_held else None,
            "extras_refusals": self.extras_refusals,
            "download_rest_until": self.rest_ends("download"),
        }

    def check(self) -> None:
        """Raise Held while YouTube work is on hold. Safe to call from any thread."""
        if until := self.hold_ends:
            raise Held(until)

    def check_extras(self) -> None:
        """Raise ExtrasHeld while subtitles and live chat are on hold."""
        if until := self.extras_hold_ends:
            raise ExtrasHeld(until)

    def rest_left(self, kind: str) -> float:
        """Seconds until another job of this kind may start; 0 when it may now."""
        return max(0.0, self._rest_until.get(rests_as(kind), 0.0) - time.monotonic())

    def rest_ends(self, kind: str) -> str | None:
        """When another job of this kind may start, or None when it may now."""
        left = self.rest_left(kind)
        return stamp(time.time() + left) if left else None

    def can_start(self, kind: str) -> bool:
        return self.rest_left(kind) <= 0

    async def started(self, kind: str) -> None:
        """A job of this kind began: the rest starts."""
        await self._rest(kind)

    async def finished(self, kind: str) -> None:
        """A job of this kind ended: the rest starts over from now."""
        await self._rest(kind)

    async def rest_range(self, kind: str) -> tuple[float, float] | None:
        """Seconds, as a range to draw from, that a job of this kind rests; None if it doesn't.
        Downloads rest for the library's download interval, checks for pace.REST."""
        kind = rests_as(kind)
        if kind == "download":
            seconds = await self._settings.get("download_interval_minutes") * 60
            low, high = pace.DOWNLOAD_REST_SPREAD
            return seconds * low, seconds * high
        return pace.REST.get(kind)

    async def interval_changed(self) -> None:
        """The download interval changed. A rest already running ends no later than one under the
        new interval would, so a shorter interval applies now rather than after the next download."""
        _, high = await self.rest_range("download")
        until = self._rest_until.get("download", 0.0)
        if until - time.monotonic() > high:
            self._rest_until["download"] = time.monotonic() + high
            await self._save()

    async def _rest(self, kind: str) -> None:
        kind = rests_as(kind)
        if rest := await self.rest_range(kind):
            self._rest_until[kind] = time.monotonic() + random.uniform(*rest)
            await self._save()

    async def load(self) -> None:
        """Read what was saved before a restart: the holds, the counts and the rests."""
        row = await self._db.fetch_one(
            "SELECT held_until, refusals, cause, reason, extras_held_until, extras_refusals, "
            "extras_reason, failures, rests FROM youtube_hold"
        )
        moment = parse_time(row["held_until"])
        self.held_until = moment.timestamp() if moment else 0.0
        self.refusals = row["refusals"]
        self.cause = row["cause"]
        self.reason = row["reason"]
        moment = parse_time(row["extras_held_until"])
        self.extras_held_until = moment.timestamp() if moment else 0.0
        self.extras_refusals = row["extras_refusals"]
        self.extras_reason = row["extras_reason"]
        self.failures = loads(row["failures"]) or {}
        for kind, until in (loads(row["rests"]) or {}).items():
            if kind in ("download", *pace.REST) and (ends := parse_time(until)):
                left = ends.timestamp() - time.time()
                self._rest_until[kind] = time.monotonic() + max(0.0, left)

    async def hold(
        self,
        seconds: float,
        reason: str | None = None,
        actor: Actor = "owner",
        cause: str = "asked",
    ) -> None:
        """Put YouTube work on hold. Nothing was refused, so the count stays, and a longer hold
        that is already running stands."""
        async with self._lock:
            if time.time() + seconds > self.held_until:
                await self._hold(seconds, cause, reason, actor)

    async def release(self, actor: Actor = "owner") -> bool:
        """End the hold on YouTube early; False if there wasn't one.

        The runs of refusals and failures stay: only calls that go through end them.
        """
        async with self._lock:
            if not self.held:
                return False
            left = self.held_until - time.time()
            self.held_until = 0.0
            await self._save("youtube.released", actor, f"Ended {span(left)} early")
            return True

    async def release_extras(self, actor: Actor = "owner") -> bool:
        """End the hold on subtitles and live chat early; False if there wasn't one.

        The count stays, so another refusal holds them for the next rung, not the first.
        """
        async with self._lock:
            if not self.extras_held:
                return False
            left = self.extras_held_until - time.time()
            self.extras_held_until = 0.0
            await self._save("youtube.extras_released", actor, f"Ended {span(left)} early")
            return True

    async def resolve_source(self, kind: str, url: str) -> Source:
        async with self._guarded("lookup", url):
            return await self._youtube.resolve_source(kind, url)

    async def list_entries(
        self,
        kind: str,
        youtube_id: str,
        video_type: str | None,
        known: set[str] | None = None,
        stop_after_known: int = 10,
        cancelled: threading.Event | None = None,
    ) -> Listing:
        async with self._guarded("check", f"{kind}:{youtube_id}"):
            return await self._youtube.list_entries(
                kind,
                youtube_id,
                video_type,
                known=known,
                stop_after_known=stop_after_known,
                cancelled=cancelled,
            )

    async def fetch_video(self, youtube_id: str) -> dict[str, Any]:
        async with self._guarded("lookup", youtube_id):
            return await self._youtube.fetch_video(youtube_id)

    async def download(
        self, request: DownloadRequest, progress: ProgressCallback, cancelled: threading.Event
    ) -> dict[str, Any]:
        started = time.monotonic()
        async with self._guarded("download", request.youtube_id):
            info = await self._youtube.download(request, progress, cancelled)
        # The video came through, so this counts as a success, but a refused extra holds the
        # subtitles of the videos after it.
        await self._succeeded(started)
        own = info["_youhoard"]
        if refused := own.get("refused"):
            await self._extras_refused(refused)
        elif own.get("subtitles") or own.get("chat_saved"):
            await self._extras_went_through(started)
        return info

    async def fetch_extras(
        self,
        request: DownloadRequest,
        have: set[str],
        have_chat: bool,
        cancelled: threading.Event,
    ) -> Extras:
        """Fetch the subtitles and live chat an archived video lacks. While they are on hold it
        raises ExtrasHeld without asking YouTube. A refused one starts the hold, as it does for a
        download."""
        self.check_extras()
        started = time.monotonic()
        async with self._guarded("extras", request.youtube_id):
            outcome = await self._youtube.fetch_extras(request, have, have_chat, cancelled)
        if outcome.refused:
            await self._extras_refused(outcome.refused)
        elif outcome.saved or outcome.chat:
            await self._extras_went_through(started)
        return outcome

    async def fetch_image(self, url: str) -> bytes:
        """Channel art from YouTube's image CDN. Rare and best-effort, so its failures aren't
        counted, but a hold stops it and a refusal starts one."""
        async with self._guarded():
            return await self._youtube.fetch_image(url)

    def versions(self) -> dict[str, str | None]:
        return self._youtube.versions()

    @asynccontextmanager
    async def _guarded(self, kind: str | None = None, subject: str = "") -> AsyncIterator[None]:
        """Refuse to start while on hold; record a refusal from YouTube and pass it on. For a kind
        of call in CALLS, keep the run of failures nothing explains; `subject` is what the call
        was about, a video, a subscription or a URL."""
        self.check()
        try:
            yield
        except Blocked as error:
            await self._refused(error)
            raise
        except Exception as error:
            if kind and is_generic(error):
                await self._failed(kind, subject, error)
            raise
        else:
            if kind and self.failures.get(kind):
                await self._went_through(kind)

    async def _refused(self, error: Blocked) -> None:
        async with self._lock:
            if self.held:
                return  # the call began before the hold, so it isn't another refusal
            self.refusals += 1
            self._refused_at = time.monotonic()
            seconds = pace.BLOCK_HOLDS[min(self.refusals, len(pace.BLOCK_HOLDS)) - 1]
            await self._hold(seconds, "refused", str(error), "app")

    async def _extras_refused(self, reason: str) -> None:
        """YouTube refused a subtitle or live chat: they go on hold, longer each time in a row.
        Everything else carries on."""
        async with self._lock:
            if self.extras_held:
                return  # the call began before the hold, so it isn't another refusal
            self.extras_refusals += 1
            self._extras_refused_at = time.monotonic()
            rung = min(self.extras_refusals, len(pace.EXTRAS_HOLDS)) - 1
            seconds = pace.EXTRAS_HOLDS[rung]
            self.extras_held_until = time.time() + seconds
            self.extras_reason = reason
            text = f"YouTube refused a subtitle or live chat; subtitles are on hold for {span(seconds)}"
            await self._save("youtube.extras_held", "app", f"{text}: {reason}")

    async def _extras_went_through(self, started: float) -> None:
        """A fetch saved a subtitle or the chat without a refusal, so YouTube has stopped
        refusing them, provided it began after the latest refusal."""
        if not self.extras_refusals:
            return
        async with self._lock:
            if self.extras_refusals and started > self._extras_refused_at:
                self.extras_refusals = 0
                await self._save()

    async def _failed(self, kind: str, subject: str, error: Exception) -> None:
        """A call failed for no particular reason. Enough of one kind in a row, each about
        something different, look like a refusal in words YouHoard doesn't know, or trouble with
        the connection; trying more only makes either worse. One video failing again says only
        that something is wrong with it, so its retries don't count. Past the streak, each
        further failure holds longer, as refusals do."""
        async with self._lock:
            run = self.failures.setdefault(kind, [])
            if subject in run:
                return
            run.append(subject)
            count = len(run)
            if count < pace.FAILURE_STREAK:
                await self._save()
                return
            rung = min(count - pace.FAILURE_STREAK, len(pace.FAILURE_HOLDS) - 1)
            seconds = pace.FAILURE_HOLDS[rung]
            if time.time() + seconds <= self.held_until:
                await self._save()  # a longer hold already stands
                return
            reason = f"{count} different {CALLS[kind]} in a row failed; the last said: {error}"
            await self._hold(seconds, "failures", reason, "app")

    async def _went_through(self, kind: str) -> None:
        """A call of this kind went through, which ends its run of failures."""
        async with self._lock:
            if self.failures.pop(kind, None):
                await self._save()

    async def _succeeded(self, started: float) -> None:
        """A download completed, so YouTube has stopped refusing, provided the download began
        after the latest refusal. One already under way when the hold started doesn't count."""
        if not self.refusals:
            return
        async with self._lock:
            if self.refusals and started > self._refused_at:
                self.refusals = 0
                await self._save()

    async def _hold(self, seconds: float, cause: str, reason: str | None, actor: Actor) -> None:
        self.held_until = time.time() + seconds
        self.cause, self.reason = cause, reason
        event, words = CAUSES[cause]
        held = f"YouTube work is on hold for {span(seconds)}"
        text = f"{words}; all {held}" if words else f"All {held}"
        await self._save(event, actor, f"{text}: {reason}" if reason else text)

    async def _save(
        self, event: str | None = None, actor: Actor = "app", detail: str | None = None
    ) -> None:
        """Write the holds, the counts and the rests and, with them, the event that changed them.
        This is the only code that writes the youtube_hold table."""
        async with self._saving, self._db.transaction() as conn:
            rests = {kind: self.rest_ends(kind) for kind in self._rest_until}
            await conn.execute(
                "UPDATE youtube_hold SET held_until = ?, refusals = ?, cause = ?, reason = ?, "
                "extras_held_until = ?, extras_refusals = ?, extras_reason = ?, "
                "failures = ?, rests = ?",
                (
                    stamp(self.held_until) if self.held_until else None,
                    self.refusals,
                    self.cause,
                    self.reason,
                    stamp(self.extras_held_until) if self.extras_held_until else None,
                    self.extras_refusals,
                    self.extras_reason,
                    dumps(self.failures),
                    dumps({kind: ends for kind, ends in rests.items() if ends}),
                ),
            )
            if event:
                level = logging.INFO if actor == "owner" else logging.WARNING
                await events.record(conn, event, actor=actor, detail=detail, level=level)
