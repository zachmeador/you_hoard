"""How the adapter sequences a download, with yt-dlp replaced by a stand-in that records its use.

The fake YouTube skips the adapter, so this is the only check that the phases are wired as
intended: media first, then best-effort subtitles, chat and SponsorBlock.
"""

import asyncio
import copy
import re
import threading
from pathlib import Path
from typing import Any

import pytest

from app import pace, youtube
from app.youtube import DownloadRequest, YouTube
from tests.test_adapter import DUBBED, fmt, http_error

SUBTITLES = {
    "en": [{"ext": "vtt", "name": "English"}],
    "de": [{"ext": "vtt", "name": "German"}],
    "live_chat": [{"ext": "json", "protocol": "youtube_live_chat_replay"}],
}
CAPTIONS = {
    "es": [{"ext": "vtt", "name": "Spanish"}],
    "fr": [{"ext": "vtt", "name": "French"}],
    "fr-orig": [{"ext": "vtt", "name": "French (Original)"}],
}
RAW = {
    **DUBBED,
    "duration": 600,
    "live_status": "not_live",
    "comment_count": 9400,
    "subtitles": SUBTITLES,
    "automatic_captions": CAPTIONS,
    "__post_extractor": lambda: {"comments": []},
}
PICKED = [
    fmt("134", "mp4", vcodec="avc1.4D401E", height=360, fps=30),
    fmt("140-0", "m4a", vcodec="none", acodec="mp4a.40.2", language="en-US"),
    fmt("140-1", "m4a", vcodec="none", acodec="mp4a.40.2", language="es"),
]


class Stub:
    """Stands in for yt_dlp.YoutubeDL and keeps every instance for inspection."""

    instances: list["Stub"] = []
    failing: set[str] = set()
    crash_on_extras = False
    # Every request sent, as the URL; the adapter has wrapped urlopen, so these passed the gate.
    requests: list[str] = []

    def __init__(self, params: dict[str, Any]) -> None:
        self.params = params
        self.processed: list[dict[str, Any]] = []
        Stub.instances.append(self)

    def urlopen(self, request: Any) -> None:
        Stub.requests.append(request)

    def __enter__(self) -> "Stub":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def extract_info(self, url: str, download: bool = False, process: bool = True):
        return copy.deepcopy(RAW)

    def sanitize_info(self, info: dict[str, Any]) -> dict[str, Any]:
        return info

    def process_ie_result(self, raw: dict[str, Any], download: bool = True) -> dict[str, Any]:
        self.processed.append(raw)
        workdir = Path(self.params["paths"]["home"]) if "paths" in self.params else None
        if self.params.get("skip_download") and self.params.get("writesubtitles"):
            self.fetch_extras(workdir)
            return raw
        if self.params.get("skip_download"):
            return {"requested_formats": PICKED}
        assert workdir is not None
        for piece in range(3):
            self.urlopen(f"https://rr1.googlevideo.com/videoplayback?piece={piece}")
        (workdir / "media.mp4").write_bytes(b"video")
        for hook in self.params["progress_hooks"]:
            hook({"status": "downloading", "downloaded_bytes": 1, "total_bytes": 2})
        return {**raw, "requested_formats": PICKED, "ext": "mp4", "comment_count": 1000}

    def fetch_extras(self, workdir: Path) -> None:
        if Stub.crash_on_extras:
            raise RuntimeError("YouTube said no")
        for hook in self.params["progress_hooks"]:
            hook({"status": "downloading"})
        for pattern in self.params["subtitleslangs"]:
            lang = re.sub(r"\\(.)", r"\1", pattern)
            self.urlopen(f"https://www.youtube.com/api/timedtext?lang={lang}")
            if lang in Stub.failing:
                continue
            suffix = "json" if lang == "live_chat" else "vtt"
            (workdir / f"media.{lang}.{suffix}").write_text("saved")


class SponsorStub:
    failing = False

    def __init__(self, downloader: Any, categories: list[str]) -> None:
        self.categories = categories

    def run(self, info: dict[str, Any]):
        if SponsorStub.failing:
            raise RuntimeError("SponsorBlock is down")
        assert info["extractor_key"] == "Youtube" and info["id"] == "dQw4w9WgXcQ"
        segment = {"start_time": 5, "end_time": 9, "category": "sponsor", "title": "Sponsor"}
        return [], {"sponsorblock_chapters": [{**segment, "type": "skip", "_categories": [1]}]}


@pytest.fixture
def stubbed(monkeypatch):
    Stub.instances, Stub.failing, Stub.crash_on_extras, Stub.requests = [], set(), False, []
    SponsorStub.failing = False
    monkeypatch.setattr(youtube.yt_dlp, "YoutubeDL", Stub)
    monkeypatch.setattr(youtube, "SponsorBlockPP", SponsorStub)
    monkeypatch.setattr(pace, "SUBTITLE_SLEEP", 0)


def download(tmp_path: Path, cancelled: threading.Event | None = None, **fields: Any):
    request = DownloadRequest(
        youtube_id="dQw4w9WgXcQ",
        workdir=tmp_path / "work",
        quality="360p",
        subtitle_languages=["en", "es", "de"],
        comments=True,
        audio_languages=["es", "en"],
        live_chat=True,
        sponsorblock=True,
        **fields,
    )
    seen: list[dict[str, Any]] = []
    info = asyncio.run(
        YouTube(request_interval=0).download(request, seen.append, cancelled or threading.Event())
    )
    return info, seen


def test_media_comes_first_and_everything_else_is_best_effort(stubbed, tmp_path):
    info, progress = download(tmp_path)
    extractor, selection, media, extras, sponsorblock = Stub.instances

    assert extractor.params["getcomments"] is True
    assert extractor.params["extractor_args"]["youtube"]["max_comments"][0] == "1000"

    selector = "bv[height<=360]+ba+ba[language=es]/bv*[height<=360]+ba/b[height<=360]/bv*+ba/b"
    assert selection.params["format"] == selector
    assert selection.params["skip_download"] is True

    assert media.params["format"] == selector
    assert media.params["allow_multiple_audio_streams"] is True
    assert media.params["merge_output_format"] == "mp4"
    assert media.params["writethumbnail"] is True
    assert "writesubtitles" not in media.params and "getcomments" not in media.params
    assert media.processed[0]["comment_count"] == 9400
    assert "__post_extractor" in media.processed[0]

    assert extras.params["skip_download"] is True and extras.params["ignoreerrors"] is True
    assert extras.params["writesubtitles"] is True and extras.params["writeautomaticsub"] is True
    assert extras.params["subtitleslangs"] == ["en", "de", "es", "live_chat"]
    assert extras.params["subtitlesformat"] == "vtt/best"
    assert extras.params["sleep_interval_subtitles"] == 0
    assert extras.processed[0] is not media.processed[0]
    assert "__post_extractor" not in extras.processed[0]

    assert info["comment_count"] == 9400  # YouTube's count, not the 1000 comments saved
    assert [track["lang"] for track in info["_youhoard"]["subtitles"]] == ["en", "de", "es"]
    assert [track["source"] for track in info["_youhoard"]["subtitles"]] == [
        "uploaded",
        "uploaded",
        "translated",
    ]
    assert (tmp_path / "work" / "media.live_chat.json").exists()
    assert info["sponsorblock_chapters"] == [
        {"start_time": 5, "end_time": 9, "category": "sponsor", "title": "Sponsor", "type": "skip"}
    ]
    assert not sponsorblock.processed  # the lookup only reads segments; nothing is processed
    assert {"status": "processing"} in progress
    assert "extras_missing" not in info["_youhoard"]
    assert info["_youhoard"]["chat_saved"] is True


def test_a_download_while_subtitles_are_on_hold_asks_for_none_and_notes_them_missing(
    stubbed, tmp_path
):
    request = DownloadRequest(
        "dQw4w9WgXcQ", tmp_path / "work", "360p", ["en", "de"], False, live_chat=True
    )
    adapter = YouTube(request_interval=0)
    adapter.extras_held = lambda: True
    info = asyncio.run(adapter.download(request, lambda _: None, threading.Event()))

    assert not any(stub.params.get("writesubtitles") for stub in Stub.instances)
    assert (tmp_path / "work" / "media.mp4").exists()
    assert info["_youhoard"]["subtitles"] == [] and info["_youhoard"]["extras_missing"] is True
    assert "refused" not in info["_youhoard"] and "chat_saved" not in info["_youhoard"]


def test_a_failed_language_is_left_out_not_fatal(stubbed, tmp_path):
    Stub.failing = {"de", "es"}
    info, _ = download(tmp_path)
    assert [track["lang"] for track in info["_youhoard"]["subtitles"]] == ["en"]
    assert info["comment_count"] == 9400
    assert info["_youhoard"]["extras_missing"] is True  # so a job fetches them later
    assert "refused" not in info["_youhoard"]


def test_a_crashing_extras_pass_still_returns_the_video(stubbed, tmp_path):
    Stub.crash_on_extras = True
    info, _ = download(tmp_path)
    assert info["_youhoard"]["subtitles"] == []
    assert (tmp_path / "work" / "media.mp4").exists()


def test_a_failed_sponsorblock_lookup_leaves_the_segments_out(stubbed, tmp_path):
    SponsorStub.failing = True
    info, _ = download(tmp_path)
    assert "sponsorblock_chapters" not in info
    assert len(info["_youhoard"]["subtitles"]) == 3


def test_nothing_extra_is_requested_unless_asked_for(stubbed, tmp_path):
    request = DownloadRequest("dQw4w9WgXcQ", tmp_path / "work", "best", [], False)
    info = asyncio.run(
        YouTube(request_interval=0).download(request, lambda _: None, threading.Event())
    )
    extractor, media, *rest = Stub.instances
    assert not rest  # no format preview, no subtitle pass
    assert extractor.params["getcomments"] is False
    assert media.params["format"] == "bv*+ba/b/bv*+ba/b"
    assert media.params["merge_output_format"] == "mp4/mkv"
    assert media.params["allow_multiple_audio_streams"] is False
    assert info["_youhoard"] == {"subtitles": []} and "sponsorblock_chapters" not in info


def test_cancelling_during_the_extras_pass_stops_the_download(stubbed, tmp_path, monkeypatch):
    cancelled = threading.Event()
    original = Stub.fetch_extras

    def cancel_then_fetch(self, workdir):
        cancelled.set()
        original(self, workdir)

    monkeypatch.setattr(Stub, "fetch_extras", cancel_then_fetch)
    with pytest.raises(youtube.Cancelled):
        download(tmp_path, cancelled)


def test_a_cancel_before_extraction_finishes_stops_early(stubbed, tmp_path):
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(youtube.Cancelled):
        download(tmp_path, cancelled)
    assert len(Stub.instances) == 1


def test_a_hold_that_begins_during_a_transfer_stops_it_at_its_next_request(
    stubbed, tmp_path, monkeypatch
):
    held = threading.Event()
    asked: list[bool] = []

    def hold_during_the_first_piece(self, url: str) -> None:
        Stub.requests.append(url)
        if "videoplayback" in url:
            held.set()

    def before_call() -> None:
        asked.append(held.is_set())
        if held.is_set():
            raise youtube.Held("2999-01-01T00:00:00Z")

    monkeypatch.setattr(Stub, "urlopen", hold_during_the_first_piece)
    adapter = YouTube(request_interval=0)
    adapter.before_call = before_call
    request = DownloadRequest("dQw4w9WgXcQ", tmp_path / "work", "best", [], False)
    with pytest.raises(youtube.Held):
        asyncio.run(adapter.download(request, lambda _: None, threading.Event()))
    assert [url for url in Stub.requests if "videoplayback" in url] == [
        "https://rr1.googlevideo.com/videoplayback?piece=0"
    ]
    assert not (tmp_path / "work" / "media.mp4").exists()
    # Asked before the call began, before the first piece and before the second, which never went.
    assert asked == [False, False, True]


def test_a_refused_piece_ends_the_download_as_a_refusal(stubbed, tmp_path, monkeypatch):
    def refuse_the_second_piece(self, url: str) -> None:
        Stub.requests.append(url)
        if url.endswith("piece=1"):
            raise http_error(429, url)

    monkeypatch.setattr(Stub, "urlopen", refuse_the_second_piece)
    request = DownloadRequest("dQw4w9WgXcQ", tmp_path / "work", "best", ["en"], False)
    with pytest.raises(youtube.Blocked, match="429"):
        asyncio.run(
            YouTube(request_interval=0).download(request, lambda _: None, threading.Event())
        )
    assert Stub.requests[-1].endswith("piece=1")  # not the third piece, nor a subtitle


def fetch_extras(tmp_path: Path, have: set[str], have_chat: bool):
    request = DownloadRequest(
        youtube_id="dQw4w9WgXcQ",
        workdir=tmp_path / "extras",
        quality=None,
        subtitle_languages=["en", "es", "de"],
        comments=False,
        live_chat=True,
    )
    return asyncio.run(
        YouTube(request_interval=0).fetch_extras(request, have, have_chat, threading.Event())
    )


def test_fetching_extras_later_asks_only_for_what_the_media_lacks(stubbed, tmp_path):
    extras = fetch_extras(tmp_path, {"en"}, False)
    extractor, fetcher = Stub.instances
    assert "writesubtitles" not in extractor.params and "getcomments" not in extractor.params
    assert fetcher.params["subtitleslangs"] == ["de", "es", "live_chat"]
    assert fetcher.params["skip_download"] is True
    assert "__post_extractor" not in fetcher.processed[0]
    assert [track.lang for track in extras.saved] == ["de", "es"]
    assert not extras.incomplete and extras.refused is None
    assert (tmp_path / "extras" / "media.live_chat.json").exists()
    assert not [url for url in Stub.requests if "googlevideo" in url]  # no media this time


def test_fetching_extras_with_nothing_missing_only_reads_the_video(stubbed, tmp_path):
    extras = fetch_extras(tmp_path, {"en", "es", "de"}, True)
    assert len(Stub.instances) == 1 and not Stub.requests
    assert extras.saved == [] and not extras.incomplete
