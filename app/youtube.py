"""The YouTube boundary: URL validation and a yt-dlp adapter that never blocks the event loop.

Every request yt-dlp sends goes through `Call.send`, so the gate sees each one, not only each call.
Tests replace `YouTube` with a fake that has the same async methods.
"""

import asyncio
import copy
import functools
import http.cookiejar
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import yt_dlp
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.globals import supported_js_runtimes
from yt_dlp.networking.exceptions import HTTPError
from yt_dlp.postprocessor import SponsorBlockPP
from yt_dlp.utils import DownloadCancelled

from app import pace
from app.config import config
from app.layout import VIDEO_ID, YOUTUBE_CHANNEL_ID
from app.tracks import (
    LIVE_CHAT,
    TRANSLATED,
    UPLOADED,
    Track,
    extra_audio,
    fits_mp4,
    plan_subtitles,
    wants_chat,
)

logger = logging.getLogger(__name__)

HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
# Where YouTube serves pages, video, captions and images from. A request anywhere else, such as
# SponsorBlock's, isn't YouTube's business and passes ungated.
YOUTUBE_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "googlevideo.com",
    "ytimg.com",
    "ggpht.com",
    "googleusercontent.com",
    "google.com",
)
PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{2,64}")
TABS = {"video": "videos", "short": "shorts", "live": "streams"}
NOT_READY = {"is_upcoming", "is_live", "post_live"}
QUALITIES = ["best", "2160p", "1440p", "1080p", "720p", "480p", "360p"]
# Resolution first, then the most playable container and codec at that resolution.
FORMAT_SORT = ["res", "ext:mp4:m4a", "vcodec:h264"]
SPONSOR_CATEGORIES = [
    "sponsor",
    "intro",
    "outro",
    "selfpromo",
    "preview",
    "filler",
    "interaction",
    "music_offtopic",
    "hook",
    "poi_highlight",
]
MAX_IMAGE_BYTES = 12_000_000
# With LOGIN_INFO, any of these makes a session signed in, by yt-dlp's reckoning.
SESSION_COOKIES = {"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"}

# Ordered checks against yt-dlp's error text; first match wins.
WAITING = ("will begin", "premieres in", "premiere will begin")
BLOCKED = (
    "not a bot",
    "captcha",
    "try again later",
    "http error 429",
    "too many requests",
    "rate-limit",
)
INACCESSIBLE = (
    "in your country",
    "members-only",
    "join this channel",
    "confirm your age",
    "age-restricted",
    "inappropriate for some users",
    "requires payment",
)
GONE = (
    "private video",
    "has been removed",
    "been terminated",
    "no longer available",
    "removed for violating",
    "copyright",
    "does not exist",
    "video unavailable",
)


class YtDlpLogger:
    """Route yt-dlp's messages to logging; a missing channel tab is expected, not an error."""

    def debug(self, message: str) -> None:
        logger.debug(message)

    def info(self, message: str) -> None:
        logger.info(message)

    def warning(self, message: str) -> None:
        logger.warning(message)

    def error(self, message: str) -> None:
        if "does not have a" in message:
            logger.info(message)
        else:
            logger.error(message)


class YouTubeError(Exception):
    """A temporary failure worth retrying later."""


class Blocked(YouTubeError):
    """YouTube is throttling or asking for a bot check."""


class Inaccessible(YouTubeError):
    """Needs a login, membership or a different region; retrying will not help."""


class Unavailable(YouTubeError):
    """The video or source is gone: private, removed or terminated."""


class NotReady(YouTubeError):
    """An upcoming premiere or a stream that has not finished."""

    def __init__(self, message: str, retry_at: float | None = None) -> None:
        super().__init__(message)
        self.retry_at = retry_at


class Cancelled(YouTubeError):
    pass


class Held(Exception):
    """YouTube work is on hold, after a refusal or because the owner asked.

    Not a YouTubeError, so the API's handlers for those don't turn it into a 502.
    """

    held = "YouTube is"

    def __init__(self, until: str) -> None:
        super().__init__(f"{self.held} on hold until {until}")
        self.until = until


class ExtrasHeld(Held):
    """A subtitle or live chat request turned away because subtitles are on hold. Everything
    else about YouTube is open."""

    held = "Subtitles are"


class Stopped(DownloadCancelled):
    """Ends a call from inside yt-dlp before it sends YouTube another request. yt-dlp lets
    DownloadCancelled through wherever it catches errors, so nothing swallows it."""


class StoppedByHold(Stopped):
    def __init__(self, until: str) -> None:
        super().__init__(f"YouTube is on hold until {until}")
        self.until = until


class StoppedByRefusal(Stopped):
    """YouTube refused an earlier request in the same call."""


def is_youtube(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith(f".{domain}") for domain in YOUTUBE_DOMAINS)


def is_translation(url: str) -> bool:
    """A machine-translated caption. YouTube limits these heavily on their own, so a refusal of one
    says little about the connection."""
    return "tlang" in parse_qs(urlparse(url).query)


def http_failure(error: BaseException) -> tuple[int, str] | None:
    """The status and URL of the HTTP response that ended a call, if one did, found among the
    errors yt-dlp wraps around it."""
    pending: list[Any] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, HTTPError):
            return current.status, current.response.url
        exc_info = getattr(current, "exc_info", None)
        pending += [
            current.__cause__,
            current.__context__,
            getattr(current, "cause", None),
            exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else None,
        ]
    return None


def classify(error: Exception) -> YouTubeError:
    if isinstance(error, YouTubeError):
        return error
    text = str(error).removeprefix("ERROR: ")
    failure = http_failure(error)
    if failure and failure[0] == 429:
        return Blocked(text)  # whatever yt-dlp's words around it
    lowered = text.lower()
    checks = (
        (WAITING, NotReady),
        (BLOCKED, Blocked),
        (INACCESSIBLE, Inaccessible),
        (GONE, Unavailable),
    )
    for words, kind in checks:
        if any(word in lowered for word in words):
            return kind(text)
    return YouTubeError(text)


def is_generic(error: Exception) -> bool:
    """A failure with nothing more specific to say: worth another try, and a sign of trouble when
    it keeps happening."""
    return type(error) is YouTubeError


class ExtrasLogger(YtDlpLogger):
    """Keeps what YouTube refused too, since subtitles and chat carry on past a failure."""

    def __init__(self) -> None:
        self.refusal: str | None = None

    def warning(self, message: str) -> None:
        super().warning(message)
        self._note(message)

    def error(self, message: str) -> None:
        super().error(message)
        self._note(message)

    def _note(self, message: str) -> None:
        if isinstance(classify(Exception(message)), Blocked):
            self.refusal = message


def youtube_url(value: str) -> str:
    value = value.strip()
    parsed = urlparse(value if "://" in value else f"https://{value}")
    if (
        parsed.scheme not in ("http", "https")
        or parsed.hostname not in HOSTS
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 80, 443)
    ):
        raise ValueError("Use a youtube.com or youtu.be URL")
    return parsed.geturl()


def parse_video_url(value: str) -> str:
    value = value.strip()
    if VIDEO_ID.fullmatch(value):
        return value
    parsed = urlparse(youtube_url(value))
    if parsed.hostname == "youtu.be":
        video_id = parsed.path.strip("/")
    elif parsed.path == "/watch":
        video_id = parse_qs(parsed.query).get("v", [""])[0]
    elif parsed.path.startswith(("/shorts/", "/live/", "/embed/", "/v/")):
        video_id = parsed.path.split("/")[2]
    else:
        video_id = ""
    if not VIDEO_ID.fullmatch(video_id):
        raise ValueError("Use a video URL, not a channel or playlist URL")
    return video_id


def parse_source_url(value: str) -> tuple[str, str]:
    """Return ("channel" | "playlist", URL to resolve)."""
    parsed = urlparse(youtube_url(value))
    query = parse_qs(parsed.query)
    playlist_id = query.get("list", [""])[0]
    if playlist_id and (parsed.path == "/playlist" or not query.get("v")):
        if not PLAYLIST_ID.fullmatch(playlist_id):
            raise ValueError("Invalid playlist ID")
        return "playlist", f"https://www.youtube.com/playlist?list={playlist_id}"
    path = parsed.path.rstrip("/")
    for tab in ("/videos", "/shorts", "/streams", "/featured", "/playlists", "/live"):
        path = path.removesuffix(tab)
    parts = path.split("/")
    if parsed.hostname != "youtu.be" and (
        (len(parts) == 2 and parts[1].startswith("@") and len(parts[1]) > 1)
        or (len(parts) == 3 and parts[1] in ("channel", "c", "user") and parts[2])
    ):
        return "channel", f"https://www.youtube.com{path}"
    raise ValueError("Use a channel URL (youtube.com/@name) or a playlist URL (…?list=…)")


def channel_url(channel_youtube_id: str) -> str:
    return f"https://www.youtube.com/channel/{channel_youtube_id}"


def video_url(youtube_id: str) -> str:
    return f"https://www.youtube.com/watch?v={youtube_id}"


def source_url(kind: str, youtube_id: str) -> str:
    if kind == "playlist":
        return f"https://www.youtube.com/playlist?list={youtube_id}"
    return channel_url(youtube_id)


def quality_height(quality: str | None) -> int | None:
    if not quality or quality == "best":
        return None
    if quality not in QUALITIES:
        raise ValueError(f"Unsupported quality: {quality}")
    return int(quality.removesuffix("p"))


def format_selector(cap: str, extra_audio_languages: list[str]) -> str:
    """Resolution first, then the original audio and any extra tracks. With extra tracks the video
    is picked on its own, so a pre-merged format does not bring a second copy of the original."""
    plain = f"bv*{cap}+ba/b{cap}/bv*+ba/b"
    if not extra_audio_languages:
        return plain
    tracks = "".join(f"+ba[language={language}]" for language in extra_audio_languages)
    return f"bv{cap}+ba{tracks}/{plain}"


def channel_art(thumbnails: list[dict[str, Any]] | None) -> tuple[list[str], list[str]]:
    """Avatar and banner URLs to try, best first: the uncropped originals (asked for as JPEG),
    then the largest square image and the widest."""

    def uncropped(name: str) -> list[str]:
        return [
            thumbnail["url"] + "-rj" if thumbnail["url"].endswith("=s0") else thumbnail["url"]
            for thumbnail in thumbnails or ()
            if thumbnail.get("id") == name and thumbnail.get("url")
        ]

    def widest(images: list[dict[str, Any]]) -> list[str]:
        return [max(images, key=lambda image: image["width"])["url"]] if images else []

    sized = [t for t in thumbnails or () if t.get("url") and t.get("width") and t.get("height")]
    squares = [t for t in sized if t["width"] == t["height"]]
    wides = [t for t in sized if t["width"] >= 2 * t["height"]]
    return (
        [*uncropped("avatar_uncropped"), *widest(squares)],
        [*uncropped("banner_uncropped"), *widest(wides)],
    )


@dataclass
class Source:
    kind: str
    youtube_id: str
    title: str
    channel_youtube_id: str | None = None
    channel_name: str | None = None
    channel_handle: str | None = None
    owner_name: str | None = None
    description: str | None = None
    subscriber_count: int | None = None
    verified: bool | None = None
    # Image URLs to try for a channel's avatar and banner, best first.
    avatars: list[str] = field(default_factory=list)
    banners: list[str] = field(default_factory=list)

    @property
    def url(self) -> str:
        return source_url(self.kind, self.youtube_id)


@dataclass
class Entry:
    youtube_id: str
    video_type: str
    title: str | None = None
    duration: int | None = None
    live_status: str | None = None
    channel_youtube_id: str | None = None
    channel_name: str | None = None
    view_count: int | None = None


@dataclass
class Listing:
    entries: list[Entry]
    # The channel's own details, which every tab listing carries.
    source: Source | None = None


@dataclass
class DownloadRequest:
    youtube_id: str
    workdir: Path
    quality: str | None
    subtitle_languages: list[str]
    comments: bool
    auto_captions: bool = True
    audio_languages: list[str] = field(default_factory=list)
    live_chat: bool = False
    sponsorblock: bool = False


@dataclass
class Extras:
    """What fetching subtitles and live chat came to."""

    # The tracks that were saved.
    saved: list[Track] = field(default_factory=list)
    # What YouTube said if it refused one that matters; a refused translation doesn't count.
    refused: str | None = None
    # The planned tracks that weren't saved, translations included, and whether the chat wasn't.
    missing: list[Track] = field(default_factory=list)
    chat_missing: bool = False
    # Whether the live chat was saved.
    chat: bool = False

    @property
    def incomplete(self) -> bool:
        return bool(self.missing or self.chat_missing)


ProgressCallback = Callable[[dict[str, Any]], None]


class Call:
    """One adapter call. Each request it sends YouTube asks the gate first, so a hold stops the
    call at its next request, mid-download included. Once YouTube refuses a request, the call
    sends it no more."""

    def __init__(self, before_request: Callable[[], None]) -> None:
        self._before_request = before_request
        # What YouTube answered when it refused a request in this call.
        self.refusal: str | None = None

    def ydl(self, options: dict[str, Any]) -> yt_dlp.YoutubeDL:
        """yt-dlp for this call. Every request it makes, from extraction to the last subtitle,
        goes through `send`: extractors, downloaders and post-processors all use its urlopen."""
        ydl = yt_dlp.YoutubeDL(options)
        ydl.urlopen = functools.partial(self.send, ydl.urlopen)
        return ydl

    def send(self, urlopen: Callable[[Any], Any], request: Any) -> Any:
        url = request if isinstance(request, str) else getattr(request, "url", "")
        if url and not is_youtube(url):
            return urlopen(request)
        if self.refusal:
            raise StoppedByRefusal(self.refusal)
        try:
            self._before_request()
        except Held as held:
            raise StoppedByHold(held.until) from held
        try:
            return urlopen(request)
        except HTTPError as error:
            if error.status == 429 and not is_translation(url):
                self.refusal = f"{error} from {urlparse(url).hostname}"
            raise


def _extract_page(ydl: yt_dlp.YoutubeDL, url: str) -> dict[str, Any]:
    """A channel tab or playlist, unprocessed. YouTube answers 404 or 410 when it doesn't exist."""
    try:
        return ydl.extract_info(url, download=False, process=False)
    except yt_dlp.utils.DownloadError as error:
        failure = http_failure(error)
        if failure and failure[0] in (404, 410):
            raise Unavailable(str(error).removeprefix("ERROR: ")) from error
        raise


class YouTube:
    def __init__(self, request_interval: float | None = None) -> None:
        self.request_interval = (
            config.YTDLP_REQUEST_INTERVAL if request_interval is None else request_interval
        )
        self._lock = asyncio.Lock()
        self._last_start = 0.0
        # Runs before each call starts and before each request it sends YouTube, on whatever thread
        # is asking. The gate sets it to raise Held while YouTube work is on hold.
        self.before_call: Callable[[], None] = lambda: None
        # Whether subtitles and live chat are on hold, so a download leaves them to its extras job.
        # The gate sets it.
        self.extras_held: Callable[[], bool] = lambda: False

    def options(self, **extra: Any) -> dict[str, Any]:
        runtime = {"path": config.YTDLP_JS_RUNTIME_PATH} if config.YTDLP_JS_RUNTIME_PATH else {}
        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "logger": YtDlpLogger(),
            "socket_timeout": 30,
            "retries": 5,
            "fragment_retries": 10,
            "extractor_retries": 3,
            "sleep_interval_requests": pace.REQUEST_SLEEP,
            "noplaylist": True,
            "js_runtimes": {config.YTDLP_JS_RUNTIME: runtime},
        }
        if config.YTDLP_COOKIE_FILE:
            options["cookiefile"] = str(config.YTDLP_COOKIE_FILE)
        options.update(extra)
        return options

    async def _turn(self) -> None:
        """Wait until a call may start, spaced from the last one's start. A hold that began while
        it waited stops it here."""
        async with self._lock:
            delay = self.request_interval - (time.monotonic() - self._last_start)
            if delay > 0:
                await asyncio.sleep(delay)
            self.before_call()
            self._last_start = time.monotonic()

    async def _run(self, work: Callable[[Call], Any], retries: int | None = None) -> Any:
        if retries is None:
            retries = pace.CALL_RETRIES
        for attempt in range(retries + 1):
            await self._turn()
            call = Call(self.before_call)
            try:
                return await asyncio.to_thread(work, call)
            except StoppedByHold as error:
                raise Held(error.until) from error
            except StoppedByRefusal as error:
                raise Blocked(str(error)) from error
            except DownloadCancelled as error:
                raise Cancelled("Cancelled") from error
            except Exception as error:
                # A refused request decides, whatever yt-dlp made of it afterwards.
                failure = Blocked(call.refusal) if call.refusal else classify(error)
                if type(failure) is not YouTubeError or attempt == retries:
                    raise failure from error
                logger.warning("yt-dlp failed, retrying: %s", failure)
                await asyncio.sleep(pace.CALL_RETRY_SLEEP * 3**attempt)

    async def resolve_source(self, kind: str, url: str) -> Source:
        def work(call: Call) -> Source:
            options = self.options(extract_flat="in_playlist", playlistend=1, noplaylist=False)
            with call.ydl(options) as ydl:
                info = _extract_page(ydl, url)
            if kind == "playlist":
                return Source(
                    kind="playlist",
                    youtube_id=info["id"],
                    title=info.get("title") or info["id"],
                    owner_name=info.get("channel") or info.get("uploader"),
                    description=info.get("description"),
                )
            source = _channel_source(info)
            if source is None:
                raise Unavailable("That URL did not resolve to a YouTube channel")
            return source

        return await self._run(work)

    async def list_entries(
        self,
        kind: str,
        youtube_id: str,
        video_type: str | None,
        known: set[str] | None = None,
        stop_after_known: int = 10,
        cancelled: threading.Event | None = None,
    ) -> Listing:
        """List a channel tab or playlist, newest first for channels.

        With `known`, stop once `stop_after_known` consecutive entries are already known;
        otherwise list everything.
        """
        if kind == "playlist":
            url = source_url("playlist", youtube_id)
        else:
            url = f"{channel_url(youtube_id)}/{TABS[video_type or 'video']}"

        def work(call: Call) -> Listing:
            options = self.options(
                extract_flat="in_playlist",
                noplaylist=False,
                sleep_interval_requests=pace.LISTING_SLEEP,
            )
            entries: list[Entry] = []
            seen: set[str] = set()
            streak = 0
            with call.ydl(options) as ydl:
                try:
                    info = _extract_page(ydl, url)
                except yt_dlp.utils.DownloadError as error:
                    if "does not have a" in str(error).lower():
                        return Listing([])  # e.g. a channel without a Shorts tab
                    raise
                source = _channel_source(info) if kind == "channel" else None
                # The entries arrive page by page, each page a request that asks the gate first.
                for raw in info.get("entries") or ():
                    if cancelled is not None and cancelled.is_set():
                        raise DownloadCancelled("Cancelled")
                    entry = _entry(raw, kind, video_type)
                    if entry is None or entry.youtube_id in seen:
                        continue
                    seen.add(entry.youtube_id)
                    entries.append(entry)
                    if known is not None:
                        streak = streak + 1 if entry.youtube_id in known else 0
                        if streak >= stop_after_known:
                            break
            return Listing(entries, source)

        return await self._run(work)

    async def fetch_video(self, youtube_id: str) -> dict[str, Any]:
        def work(call: Call) -> dict[str, Any]:
            with call.ydl(self.options()) as ydl:
                info = ydl.extract_info(video_url(youtube_id), download=False, process=False)
                return ydl.sanitize_info(info)

        return await self._run(work)

    async def fetch_image(self, url: str) -> bytes:
        """An image from YouTube's CDN, such as a channel's avatar. It takes its turn like a call."""
        if urlparse(url).scheme != "https":
            raise YouTubeError("Image URLs must use https")
        await self._turn()
        timeout = httpx.Timeout(15, connect=5)
        try:
            async with httpx.AsyncClient(
                timeout=timeout, follow_redirects=True, max_redirects=3
            ) as client:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > MAX_IMAGE_BYTES:
                            raise YouTubeError("The image is too large")
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            text = (
                f"HTTP Error {status}: {error.response.reason_phrase} from {error.request.url.host}"
            )
            raise (Blocked if status == 429 else YouTubeError)(text) from error
        return bytes(data)

    async def download(
        self,
        request: DownloadRequest,
        progress: ProgressCallback,
        cancelled: threading.Event,
    ) -> dict[str, Any]:
        """Download into request.workdir as media.<ext> with sidecars; return the final info.

        The video and its audio tracks come first and can fail the download. Subtitles, live chat
        and SponsorBlock segments follow on a best-effort basis, so a failure there costs only
        the extra. The info's `_youhoard.subtitles` lists the tracks that were saved,
        `_youhoard.refused` says what YouTube answered if it refused one that matters,
        `_youhoard.chat_saved` is set when the live chat was saved, and
        `_youhoard.extras_missing` is set when any planned track or the chat wasn't saved, for
        whatever reason, so that a later job can fetch it. While subtitles are on hold none are
        asked for, and all are noted missing.
        """

        def check_cancelled() -> None:
            if cancelled.is_set():
                raise DownloadCancelled("Cancelled")

        def hook(data: dict[str, Any]) -> None:
            check_cancelled()
            progress(data)

        def postprocessor_hook(data: dict[str, Any]) -> None:
            if data.get("status") == "started":
                progress({"status": "processing"})

        height = quality_height(request.quality)
        cap = f"[height<={height}]" if height else ""

        def work(call: Call) -> dict[str, Any]:
            request.workdir.mkdir(parents=True, exist_ok=True)
            extraction = self.options(
                getcomments=request.comments,
                extractor_args={"youtube": {"max_comments": ["1000", "all", "100"]}},
            )
            # The extractor stays open: it fetches the comments while the video is processed.
            with call.ydl(extraction) as extractor:
                raw = extractor.extract_info(
                    video_url(request.youtube_id), download=False, process=False
                )
                status = raw.get("live_status")
                if status in NOT_READY:
                    raise NotReady(
                        f"Not available for download yet ({status.replace('_', ' ')})",
                        raw.get("release_timestamp"),
                    )
                check_cancelled()
                tracks = plan_subtitles(raw, request.subtitle_languages, request.auto_captions)
                chat = wants_chat(raw, request.live_chat)
                audio = extra_audio(raw, request.audio_languages)
                comment_count = raw.get("comment_count")
                pristine = copy.deepcopy(raw)
                pristine.pop("__post_extractor", None)

                selector = format_selector(cap, audio)
                # Several audio streams make yt-dlp pick MKV; MP4 holds them when the codecs fit.
                merge = (
                    "mp4"
                    if audio and fits_mp4(self._selected(call, pristine, selector))
                    else "mp4/mkv"
                )
                options = self.options(
                    format=selector,
                    format_sort=FORMAT_SORT,
                    merge_output_format=merge,
                    allow_multiple_audio_streams=bool(audio),
                    paths={"home": str(request.workdir), "temp": str(request.workdir)},
                    outtmpl={"default": "media.%(ext)s"},
                    writethumbnail=True,
                    postprocessors=[
                        {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
                        {"key": "FFmpegMetadata", "add_metadata": True, "add_chapters": True},
                    ],
                    progress_hooks=[hook],
                    postprocessor_hooks=[postprocessor_hook],
                )
                with call.ydl(options) as ydl:
                    info = ydl.sanitize_info(ydl.process_ie_result(raw, download=True))

            if comment_count is not None:
                info["comment_count"] = comment_count  # yt-dlp replaces it with the number saved
            extras = Extras()
            if tracks or chat:
                progress({"status": "processing"})
                if self.extras_held():
                    extras = Extras(missing=tracks, chat_missing=chat)
                else:
                    extras = self._extras(call, pristine, request, tracks, chat, check_cancelled)
            info["_youhoard"] = {"subtitles": [track.as_dict() for track in extras.saved]}
            if extras.refused:
                info["_youhoard"]["refused"] = extras.refused
            if extras.chat:
                info["_youhoard"]["chat_saved"] = True
            if extras.incomplete:
                info["_youhoard"]["extras_missing"] = True
            if request.sponsorblock:
                check_cancelled()
                segments = self._segments(call, pristine)
                if segments is not None:
                    info["sponsorblock_chapters"] = segments
            return info

        return await self._run(work, retries=0)

    def _selected(self, call: Call, raw: dict[str, Any], selector: str) -> list[dict[str, Any]]:
        """The formats a selector picks, without downloading anything."""
        options = self.options(
            format=selector,
            format_sort=FORMAT_SORT,
            allow_multiple_audio_streams=True,
            skip_download=True,
        )
        with call.ydl(options) as ydl:
            info = ydl.process_ie_result(copy.deepcopy(raw), download=False)
        return info.get("requested_formats") or [info]

    async def fetch_extras(
        self,
        request: DownloadRequest,
        have: set[str],
        have_chat: bool,
        cancelled: threading.Event,
    ) -> Extras:
        """Fetch the subtitles and live chat the request asks for and `have` doesn't cover, for a
        video already archived, into request.workdir as media.<lang>.vtt and media.live_chat.json.
        The job retries on `pace.RETRY_DELAYS`, as downloads do."""

        def check_cancelled() -> None:
            if cancelled.is_set():
                raise DownloadCancelled("Cancelled")

        def work(call: Call) -> Extras:
            request.workdir.mkdir(parents=True, exist_ok=True)
            with call.ydl(self.options()) as ydl:
                raw = ydl.extract_info(video_url(request.youtube_id), download=False, process=False)
            check_cancelled()
            tracks = [
                track
                for track in plan_subtitles(raw, request.subtitle_languages, request.auto_captions)
                if track.lang not in have
            ]
            chat = wants_chat(raw, request.live_chat) and not have_chat
            pristine = copy.deepcopy(raw)
            pristine.pop("__post_extractor", None)
            if not (tracks or chat):
                return Extras()
            return self._extras(call, pristine, request, tracks, chat, check_cancelled)

        return await self._run(work, retries=0)

    def _extras(
        self,
        call: Call,
        raw: dict[str, Any],
        request: DownloadRequest,
        tracks: list[Track],
        chat: bool,
        check_cancelled: Callable[[], None],
    ) -> Extras:
        """Fetch subtitles and live chat next to the media. A refused translation doesn't count
        as a refusal: YouTube limits those heavily on their own, so losing one says little about
        the connection.

        Once YouTube refuses a track, the rest aren't asked for. A hold stops the download, which
        picks up later from the media already in its folder."""
        log = ExtrasLogger()
        languages = [re.escape(track.lang) for track in tracks]
        if chat:
            languages.append(LIVE_CHAT)
        options = self.options(
            format="bv*+ba/b",
            ignore_no_formats_error=True,
            skip_download=True,
            ignoreerrors=True,
            logger=log,
            paths={"home": str(request.workdir), "temp": str(request.workdir)},
            outtmpl={"default": "media.%(ext)s"},
            writesubtitles=True,
            writeautomaticsub=any(track.source != UPLOADED for track in tracks),
            subtitleslangs=languages,
            subtitlesformat="vtt/best",
            sleep_interval_subtitles=pace.SUBTITLE_SLEEP,
            postprocessors=[
                {"key": "FFmpegSubtitlesConvertor", "format": "vtt", "when": "before_dl"}
            ],
            progress_hooks=[lambda data: check_cancelled()],
        )
        try:
            with call.ydl(options) as ydl:
                ydl.process_ie_result(raw, download=True)
        except StoppedByRefusal:
            pass  # the tracks it cost are counted below
        except DownloadCancelled:
            raise
        except Exception as error:
            log.warning(f"Subtitles for {request.youtube_id} failed: {error}")
        saved = [
            track for track in tracks if (request.workdir / f"media.{track.lang}.vtt").is_file()
        ]
        missing = [track for track in tracks if track not in saved]
        lost = {track.source for track in missing} - {TRANSLATED}
        chat_missing = chat and not (request.workdir / "media.live_chat.json").is_file()
        refusal = call.refusal or log.refusal
        return Extras(
            saved,
            refusal if lost or chat_missing else None,
            missing,
            chat_missing,
            chat=chat and not chat_missing,
        )

    def _segments(self, call: Call, raw: dict[str, Any]) -> list[dict[str, Any]] | None:
        """SponsorBlock segments for the video, or None if the lookup failed."""
        try:
            with call.ydl(self.options()) as ydl:
                _, info = SponsorBlockPP(ydl, categories=SPONSOR_CATEGORIES).run(
                    {
                        "id": raw["id"],
                        "extractor_key": raw.get("extractor_key"),
                        "duration": raw.get("duration"),
                    }
                )
        except Exception as error:
            logger.warning("SponsorBlock lookup for %s failed: %s", raw.get("id"), error)
            return None
        keys = ("start_time", "end_time", "category", "title", "type")
        return [
            {key: segment.get(key) for key in keys} for segment in info["sponsorblock_chapters"]
        ]

    def versions(self) -> dict[str, str | None]:
        return runtime_versions()


def cookie_state(path: Path | None) -> str:
    """What a cookie file offers, as far as can be told without asking YouTube: "none",
    "unreadable", "anonymous" or "signed_in"."""
    if not path or not path.is_file():
        return "none"
    jar = YoutubeDLCookieJar(str(path))
    try:
        jar.load()
    except (OSError, ValueError, http.cookiejar.LoadError):
        return "unreadable"
    names = {
        cookie.name
        for cookie in jar
        if cookie.domain.endswith("youtube.com") and not cookie.is_expired()
    }
    return "signed_in" if "LOGIN_INFO" in names and names & SESSION_COOKIES else "anonymous"


@functools.cache
def runtime_versions() -> dict[str, str | None]:
    runtime = None
    runtime_class = supported_js_runtimes.value.get(config.YTDLP_JS_RUNTIME)
    if runtime_class:
        info = runtime_class(path=config.YTDLP_JS_RUNTIME_PATH).info
        if info and info.supported:
            runtime = f"{info.name} {info.version}"
    return {"yt_dlp": yt_dlp.version.__version__, "js_runtime": runtime}


def _entry(raw: dict[str, Any] | None, kind: str, video_type: str | None) -> Entry | None:
    if not raw or not VIDEO_ID.fullmatch(str(raw.get("id") or "")):
        return None
    if kind == "channel":
        entry_type = video_type or "video"
    elif "/shorts/" in str(raw.get("url") or ""):
        entry_type = "short"
    elif raw.get("live_status") in ("was_live", "post_live", "is_live", "is_upcoming"):
        entry_type = "live"
    else:
        entry_type = "video"
    duration, views = raw.get("duration"), raw.get("view_count")
    channel_id = raw.get("channel_id")
    return Entry(
        youtube_id=raw["id"],
        video_type=entry_type,
        title=raw.get("title"),
        duration=int(duration) if isinstance(duration, int | float) else None,
        live_status=raw.get("live_status"),
        channel_youtube_id=channel_id if YOUTUBE_CHANNEL_ID.fullmatch(str(channel_id)) else None,
        channel_name=raw.get("channel") or raw.get("uploader"),
        view_count=int(views) if isinstance(views, int | float) else None,
    )


def _channel_source(info: dict[str, Any]) -> Source | None:
    channel_id = info.get("channel_id") or info.get("id")
    if not channel_id or not channel_id.startswith("UC"):
        return None
    name = info.get("channel") or info.get("uploader") or info.get("title") or channel_id
    handle = info.get("uploader_id")
    avatars, banners = channel_art(info.get("thumbnails"))
    return Source(
        kind="channel",
        youtube_id=channel_id,
        title=name,
        channel_youtube_id=channel_id,
        channel_name=name,
        channel_handle=handle if handle and handle.startswith("@") else None,
        description=info.get("description"),
        subscriber_count=info.get("channel_follower_count"),
        verified=bool(info.get("channel_is_verified")),
        avatars=avatars,
        banners=banners,
    )
