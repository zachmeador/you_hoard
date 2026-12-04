"""A bot check puts all YouTube work on hold, and jobs rest between one another."""

import asyncio
import contextlib
import logging
import time

import pytest
from yt_dlp.utils import DownloadError

from app import pace
from app.db import parse_time, utcnow
from app.gate import YouTubeGate
from app.youtube import (
    Blocked,
    Held,
    Inaccessible,
    Unavailable,
    YouTubeError,
    classify,
)
from tests.fake_youtube import AVATAR, AVATAR_URL, CHANNEL_ID
from tests.test_details import sidecar_of
from tests.test_jobs import hold_queue
from tests.test_library import VIDEO, add
from tests.test_subscriptions import CHANNEL_URL, PLAYLIST_URL, check, ids, seed_tab, subscribe

BOT = "Sign in to confirm you're not a bot"
AGE_GATE = "Sign in to confirm your age. This video may be inappropriate for some users."
COOKIES = "Use --cookies-from-browser or --cookies for the authentication."
RATE_LIMIT = "Unable to download video subtitles for 'en': HTTP Error 429: Too Many Requests"
IDS = ["botcheck001", "botcheck002", "botcheck003"]
LOOKUP = "lookup00001"


def refusal(text: str, youtube_id: str = IDS[0]) -> YouTubeError:
    """What the adapter raises when yt-dlp fails with this message."""
    return classify(DownloadError(f"ERROR: [youtube] {youtube_id}: {text}"))


def one_at_a_time(archive) -> None:
    response = archive.client.put("/api/settings", json={"max_concurrent_downloads": 1})
    assert response.status_code == 200, response.text


def download_rest(archive, monkeypatch, seconds: float) -> None:
    """Make every download rest exactly this long."""
    monkeypatch.setattr(pace, "DOWNLOAD_REST_SPREAD", (1.0, 1.0))
    archive.call(archive.app.state.settings.update, {"download_interval_minutes": seconds / 60})


def downloads(archive) -> list[str]:
    return [call[1].youtube_id for call in archive.youtube.calls if call[0] == "download"]


def queue_stopped(archive, youtube_ids: list[str]) -> list[dict]:
    """Queue videos with the workers stopped, so none is tried before all are queued."""
    one_at_a_time(archive)
    runner = archive.app.state.runner
    archive.call(runner.stop)
    videos = []
    for youtube_id in youtube_ids:
        if youtube_id not in archive.youtube.videos:
            archive.youtube.add(youtube_id)
        videos.append(add(archive, youtube_id))
    archive.call(runner.start)
    return videos


def queue_blocked(archive) -> list[dict]:
    """Queue three videos; the first one meets a bot check."""
    archive.youtube.download_failures[IDS[0]] = Blocked(BOT)
    videos = queue_stopped(archive, IDS)
    archive.wait(lambda: archive.gate.held)
    archive.wait(
        lambda: all(archive.job(video["job_id"])["state"] == "waiting" for video in videos)
    )
    return videos


def refuse(archive) -> None:
    """YouTube refuses a lookup: the hold starts, or the next and longer one."""
    archive.youtube.failures[LOOKUP] = Blocked(BOT)
    with pytest.raises(Blocked):
        archive.call(archive.gate.fetch_video, LOOKUP)


def release(archive) -> None:
    assert archive.client.post("/api/jobs/release-youtube").status_code == 200


def release_extras(archive) -> None:
    assert archive.client.post("/api/jobs/release-extras").status_code == 200


def hold(archive, hours: float = 6) -> None:
    response = archive.client.post("/api/jobs/hold-youtube", json={"hours": hours})
    assert response.status_code == 200, response.text


def held_for(gate: YouTubeGate) -> float:
    return gate.held_until - time.time()


def extras_held_for(gate: YouTubeGate) -> float:
    return gate.extras_held_until - time.time()


def second_hold(archive, succeed) -> float:
    """Seconds the second hold lasts when `succeed` runs between the two refusals."""
    refuse(archive)
    assert 3590 < held_for(archive.gate) <= 3600
    release(archive)
    succeed()
    refuse(archive)
    return held_for(archive.gate)


def reloaded(archive) -> YouTubeGate:
    """A gate that has read what the running one saved, as after a restart."""
    gate = YouTubeGate(archive.youtube, archive.app.state.db, archive.app.state.settings)
    archive.call(gate.load)
    return gate


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        (f"{AGE_GATE} {COOKIES}", Inaccessible),
        (f"Sign in to confirm you’re not a bot. {COOKIES}", Blocked),
        (f"Sign in to confirm you're not a bot. {COOKIES}", Blocked),
        ("Video unavailable. YouTube is requiring a captcha challenge before playback", Blocked),
        ("Video unavailable", Unavailable),
    ],
    ids=["age gate", "bot check", "bot check, straight apostrophe", "captcha", "gone"],
)
def test_the_classifier_tells_refusals_from_age_gates_and_gone_videos(text, kind):
    assert type(refusal(text)) is kind


def test_a_bot_check_holds_every_download_instead_of_each_trying(archive):
    videos = queue_blocked(archive)
    time.sleep(0.2)  # time enough for the worker to have moved on to the next job
    assert downloads(archive) == [IDS[0]]

    ends = archive.client.get("/api/jobs").json()["youtube_held_until"]
    assert ends and archive.client.get("/api/system").json()["youtube_held_until"] == ends
    assert 3590 < held_for(archive.gate) <= 3600
    for video in videos:
        job = archive.job(video["job_id"])
        assert job["status"] == "queued" and job["state"] == "waiting"
        assert (job["waiting_on"], job["waits_until"]) == ("youtube", ends)
    first, *others = (archive.job(video["job_id"]) for video in videos)
    assert first["attempts"] == 0 and first["error"] == BOT  # the block isn't the job's fault
    assert (first["reason"], first["refusals"]) == ("refused", 1)
    assert [(job["reason"], job["refusals"]) for job in others] == [(None, 0), (None, 0)]

    archive.youtube.download_failures.clear()
    release(archive)
    for video in videos:
        archive.wait_job(video["job_id"])
    assert archive.client.get("/api/jobs").json()["youtube_held_until"] is None


def test_holds_grow_while_youtube_keeps_refusing_and_reset_after_a_success(archive):
    queue_blocked(archive)
    gate = archive.gate
    archive.youtube.download_failures[IDS[1]] = Blocked(BOT)
    release(archive)
    archive.wait(lambda: gate.held)  # the next video meets the check too
    assert 7190 < held_for(gate) <= 7200

    archive.youtube.download_failures.clear()
    release(archive)
    archive.wait_idle()
    archive.youtube.add("botcheck004")
    archive.youtube.download_failures["botcheck004"] = Blocked(BOT)
    add(archive, "botcheck004")
    archive.wait(lambda: gate.held)
    assert 3590 < held_for(gate) <= 3600  # back to an hour


def test_a_check_that_succeeds_does_not_reset_the_backoff(archive):
    seed_tab(archive, "video", ids("vid", 2))
    sub = subscribe(archive)
    assert 7190 < second_hold(archive, lambda: check(archive, sub, full=True)) <= 7200
    assert archive.gate.refusals == 2


def test_a_lookup_that_succeeds_does_not_reset_the_backoff(archive):
    archive.youtube.add(VIDEO)

    def look_up() -> None:
        response = archive.client.post("/api/videos/resolve", json={"url": VIDEO})
        assert response.status_code == 200, response.text

    assert 7190 < second_hold(archive, look_up) <= 7200
    assert archive.gate.refusals == 2


def test_a_download_that_succeeds_resets_the_backoff(archive):
    video = ids("vid", 1)[0]
    seed_tab(archive, "video", [video])
    sub = subscribe(archive)

    def download() -> None:
        queued = archive.client.post(f"/api/subscriptions/{sub['id']}/entries/{video}/download")
        archive.wait_job(queued.json()["job_id"])

    assert 3590 < second_hold(archive, download) <= 3600


def test_an_age_gated_video_fails_alone_instead_of_holding_the_queue(archive):
    age_gated, other = IDS[:2]
    archive.youtube.download_failures[age_gated] = refusal(f"{AGE_GATE} {COOKIES}", age_gated)
    first, second = queue_stopped(archive, [age_gated, other])

    failed = archive.wait_job(first["job_id"], "failed")
    assert failed["attempts"] == 1 and "confirm your age" in failed["error"]
    archive.wait_job(second["job_id"])
    assert not archive.gate.held and archive.gate.refusals == 0


def test_a_refused_video_goes_behind_the_others_so_it_cannot_hold_up_the_queue(archive):
    stuck, *others = IDS
    first, *rest = queue_blocked(archive)
    release(archive)
    for video in rest:
        archive.wait_job(video["job_id"])
    archive.wait(lambda: archive.gate.held)  # its turn comes round again, last
    assert downloads(archive) == [stuck, *others, stuck]
    assert archive.job(first["job_id"])["status"] == "queued"


def test_a_refused_job_goes_behind_every_job_youtube_has_not_refused(archive):
    stuck, middle, low = IDS
    one_at_a_time(archive)
    runner = archive.app.state.runner
    archive.call(runner.stop)
    archive.youtube.download_failures[stuck] = Blocked(BOT)
    for youtube_id in IDS:
        archive.youtube.add(youtube_id)
    jobs = [add(archive, youtube_id)["job_id"] for youtube_id in IDS]
    for job_id, priority in zip(jobs, (10, 5, 0), strict=True):
        archive.sql("UPDATE jobs SET priority = ? WHERE id = ?", (priority, job_id))
    archive.call(runner.start)
    archive.wait(lambda: archive.gate.held)
    release(archive)
    archive.wait(lambda: len(downloads(archive)) == 4)
    # The refused job has the highest priority and still goes last.
    assert downloads(archive) == [stuck, middle, low, stuck]


def test_a_run_of_different_downloads_failing_holds_youtube_for_an_hour(archive):
    failing = [f"failure{n:04d}" for n in range(pace.FAILURE_STREAK + 1)]
    for youtube_id in failing:
        archive.youtube.add(youtube_id)
        archive.youtube.download_failures[youtube_id] = YouTubeError("HTTP Error 503: Unavailable")
    queue_stopped(archive, failing)
    archive.wait(lambda: archive.gate.held)
    time.sleep(0.2)  # time enough for the worker to have moved on to the next job
    assert downloads(archive) == failing[: pace.FAILURE_STREAK]
    assert 3590 < held_for(archive.gate) <= 3600
    assert archive.gate.refusals == 0  # nothing was refused, so this stays off the ladder


def test_a_completed_download_ends_the_streak_of_failures(archive):
    failing = [f"failure{n:04d}" for n in range(pace.FAILURE_STREAK * 2 - 1)]
    completed = "completed01"
    archive.youtube.add(completed)
    for youtube_id in failing:
        archive.youtube.add(youtube_id)
        archive.youtube.download_failures[youtube_id] = YouTubeError("HTTP Error 503: Unavailable")
    # One short of a streak, a success, then a full streak: only the last failure holds.
    order = [*failing[: pace.FAILURE_STREAK - 1], completed, *failing[pace.FAILURE_STREAK - 1 :]]
    queue_stopped(archive, order)
    archive.wait(lambda: archive.gate.held)
    time.sleep(0.2)  # time enough for the worker to have moved on to the next job
    assert downloads(archive) == order
    assert 3590 < held_for(archive.gate) <= 3600


def test_pausing_and_holding_leave_a_retry_backoff_and_a_premiere_wait_as_they_were(archive):
    retry, premiere = IDS[:2]
    archive.youtube.add(retry)
    archive.youtube.download_failures[retry] = YouTubeError("HTTP Error 503: Unavailable")
    archive.youtube.add(premiere, live_status="is_upcoming")
    jobs = [add(archive, youtube_id)["job_id"] for youtube_id in (retry, premiere)]

    def waits() -> dict[int, str | None]:
        return {
            row["id"]: row["run_after"] for row in archive.sql("SELECT id, run_after FROM jobs")
        }

    archive.wait(lambda: all(waits().values()))  # each has its own wait
    before = waits()
    hold(archive)
    assert waits() == before  # a hold writes to no job
    release(archive)
    assert waits() == before  # and neither does releasing it
    for action in ("pause", "resume"):
        assert archive.client.post(f"/api/jobs/{jobs[0]}/{action}").status_code == 200
        assert waits() == before


def test_a_job_resumed_or_queued_during_a_hold_is_waiting_on_youtube_never_queued(archive):
    runner = archive.app.state.runner
    archive.call(runner.stop)
    for youtube_id in (*IDS, LOOKUP):
        archive.youtube.add(youtube_id)
    held, resumed, retried, again = (add(archive, youtube_id) for youtube_id in (*IDS, LOOKUP))
    assert archive.client.post(f"/api/jobs/{resumed['job_id']}/pause").status_code == 200
    for video in (retried, again):
        assert archive.client.post(f"/api/jobs/{video['job_id']}/cancel").status_code == 200
    hold(archive)

    assert archive.client.post(f"/api/jobs/{resumed['job_id']}/resume").status_code == 200
    assert archive.client.post(f"/api/jobs/{retried['job_id']}/retry").status_code == 200
    queued = archive.client.post(f"/api/videos/{again['id']}/download", json={})
    new_job = queued.json()["job_id"]
    assert new_job != again["job_id"]
    until = archive.gate.hold_ends
    jobs = [held["job_id"], resumed["job_id"], retried["job_id"], new_job]
    for job_id in jobs:
        job = archive.job(job_id)
        assert (job["status"], job["state"]) == ("queued", "waiting")
        assert (job["waiting_on"], job["waits_until"]) == ("youtube", until)
    counts = archive.client.get("/api/jobs").json()["counts"]
    assert counts["queued"] == 0 and counts["waiting"] == 4
    assert archive.jobs(status="queued") == []

    release(archive)
    for job_id in jobs:
        job = archive.job(job_id)
        assert (job["state"], job["waiting_on"], job["waits_until"]) == ("queued", None, None)


def test_the_gate_stops_the_adapters_calls_while_on_hold(archive):
    assert archive.youtube.before_call == archive.gate.check
    archive.gate.check()  # nothing is on hold
    hold(archive)
    with pytest.raises(Held):
        archive.gate.check()


def test_a_refused_subtitle_holds_only_subtitles_and_the_next_download_runs(archive):
    kept, next_up = IDS[:2]
    archive.youtube.add(kept, refused_extras=RATE_LIMIT)
    first, second = queue_stopped(archive, [kept, next_up])
    archive.wait_job(first["job_id"])
    archive.wait_job(second["job_id"])

    gate = archive.gate
    assert gate.extras_held and not gate.held
    assert gate.extras_reason == RATE_LIMIT and gate.extras_refusals == 1
    assert gate.refusals == 0  # YouTube refused an extra, not the video: off the ladder
    assert 86390 < extras_held_for(gate) <= 86400
    assert downloads(archive) == [kept, next_up]
    assert archive.youtube.extras_asked == [kept]  # the next one didn't ask for any
    video = archive.client.get(f"/api/videos/{first['id']}").json()
    assert video["status"] == "archived"
    assert "refused" not in sidecar_of(archive, video)["_youhoard"]
    done = archive.job(first["job_id"])
    assert "refused" in done["result"]
    assert "refused, to be fetched later" in archive.events(job_id=first["job_id"])[0]["detail"]
    extras = archive.job(done["result"]["extras_job"])
    assert (extras["kind"], extras["state"], extras["waiting_on"]) == (
        "extras",
        "waiting",
        "extras",
    )
    assert extras["waits_until"] == gate.extras_hold_ends
    behind = archive.job(archive.job(second["job_id"])["result"]["extras_job"])
    assert (behind["state"], behind["waiting_on"]) == ("waiting", "extras")


def test_a_download_during_the_subtitle_hold_asks_for_no_subtitles_and_queues_its_extras_job(
    archive,
):
    video = IDS[0]
    archive.youtube.add(video, chat=[], subtitles={"en": "English"})
    archive.client.put("/api/settings", json={"live_chat": True})
    archive.call(archive.gate._extras_refused, RATE_LIMIT)
    assert archive.gate.extras_held

    queued = add(archive, video)
    done = archive.wait_job(queued["job_id"])
    assert archive.youtube.extras_asked == []
    saved = archive.client.get(f"/api/videos/{queued['id']}").json()
    assert saved["status"] == "archived"
    assert archive.sql("SELECT subtitle_tracks FROM videos")[0]["subtitle_tracks"] in (None, "[]")
    extras = archive.job(done["result"]["extras_job"])
    assert (extras["state"], extras["waiting_on"]) == ("waiting", "extras")
    assert archive.gate.extras_refusals == 1  # asking nothing refused nothing, nor saved anything


def test_a_refused_subtitle_leaves_checks_and_downloads_running(archive):
    archive.youtube.add(IDS[0], refused_extras=RATE_LIMIT)
    first = add(archive, IDS[0])
    archive.wait_job(first["job_id"])
    assert archive.gate.extras_held

    video = ids("vid", 1)[0]
    seed_tab(archive, "video", [video])
    sub = subscribe(archive)
    check(archive, sub)
    queued = archive.client.post(f"/api/subscriptions/{sub['id']}/entries/{video}/download")
    archive.wait_job(queued.json()["job_id"])
    assert not archive.gate.held and archive.gate.extras_held


def test_the_subtitle_hold_grows_with_each_refusal_in_a_row(archive):
    gate = archive.gate
    for rung in pace.EXTRAS_HOLDS:
        archive.call(gate._extras_refused, RATE_LIMIT)
        assert rung - 10 < extras_held_for(gate) <= rung
        archive.call(gate._extras_refused, RATE_LIMIT)  # while it holds, another changes nothing
        assert rung - 10 < extras_held_for(gate) <= rung
        assert archive.call(gate.release_extras)
    assert gate.extras_refusals == len(pace.EXTRAS_HOLDS)
    archive.call(gate._extras_refused, RATE_LIMIT)
    assert pace.EXTRAS_HOLDS[-1] - 10 < extras_held_for(gate) <= pace.EXTRAS_HOLDS[-1]
    assert gate.extras_refusals == len(pace.EXTRAS_HOLDS) + 1
    assert archive.client.get("/api/system").json()["extras_refusals"] == gate.extras_refusals


def test_a_fetch_that_saves_a_subtitle_resets_the_subtitle_ladder(archive):
    video = IDS[0]
    archive.youtube.add(video)
    done = archive.wait_job(add(archive, video)["job_id"])
    assert "extras_job" not in done["result"]

    archive.call(archive.gate._extras_refused, RATE_LIMIT)
    archive.call(archive.gate.release_extras)
    assert archive.gate.extras_refusals == 1

    other = IDS[1]
    archive.youtube.add(other)
    archive.wait_job(add(archive, other)["job_id"])
    assert archive.gate.extras_refusals == 0  # its subtitle was saved without a refusal
    assert archive.client.get("/api/system").json()["extras_refusals"] == 0


def test_a_fetch_that_began_before_the_refusal_does_not_reset_the_subtitle_ladder(archive):
    archive.call(archive.gate._extras_refused, RATE_LIMIT)
    archive.call(archive.gate.release_extras)
    archive.call(archive.gate._extras_went_through, time.monotonic() - 100)
    assert archive.gate.extras_refusals == 1


def test_the_owner_can_release_the_subtitle_hold_and_the_count_stays(archive):
    archive.call(archive.gate._extras_refused, RATE_LIMIT)
    until = archive.gate.extras_hold_ends
    assert archive.client.get("/api/jobs").json()["extras_held_until"] == until

    response = archive.client.post("/api/jobs/release-extras")
    assert response.status_code == 200 and response.json() == {"ok": True}
    status = archive.client.get("/api/jobs").json()
    assert status["extras_held_until"] is None and status["extras_hold_reason"] is None
    assert status["extras_refusals"] == 1
    assert [e["event"] for e in archive.events()[:2]] == [
        "youtube.extras_released",
        "youtube.extras_held",
    ]
    assert archive.events()[0]["actor"] == "owner" and archive.events()[1]["actor"] == "app"
    assert archive.client.post("/api/jobs/release-extras").status_code == 200  # none left: no-op


def test_the_subtitle_hold_survives_a_restart(archive):
    archive.call(archive.gate._extras_refused, RATE_LIMIT)
    restarted = reloaded(archive)
    assert restarted.extras_held and restarted.extras_hold_ends == archive.gate.extras_hold_ends
    assert restarted.extras_refusals == 1 and restarted.extras_reason == RATE_LIMIT
    assert not restarted.held


def test_a_download_with_refused_extras_still_counts_as_a_success(archive):
    video = ids("vid", 1)[0]
    seed_tab(archive, "video", [video])
    sub = subscribe(archive)
    archive.youtube.videos[video].refused_extras = RATE_LIMIT
    refuse(archive)
    release(archive)
    queued = archive.client.post(f"/api/subscriptions/{sub['id']}/entries/{video}/download")
    archive.wait_job(queued.json()["job_id"])
    assert archive.gate.refusals == 0  # the video came through, so the ladder starts over
    assert not archive.gate.held and archive.gate.extras_held


def test_refusals_that_arrive_together_count_once(archive, caplog):
    caplog.set_level(logging.WARNING)
    archive.youtube.source_failure = Blocked(BOT)

    async def list_twice():
        return await asyncio.gather(
            *(archive.gate.list_entries("channel", CHANNEL_ID, "video") for _ in range(2)),
            return_exceptions=True,
        )

    results = archive.call(list_twice)
    assert all(isinstance(result, Blocked) for result in results)
    assert archive.gate.refusals == 1 and 3590 < held_for(archive.gate) <= 3600
    logged = [record for record in caplog.records if "YouTube refused a request;" in record.message]
    assert len(logged) == 1


def test_the_hold_and_the_backoff_survive_a_restart(archive):
    refuse(archive)
    gate = archive.gate

    restarted = reloaded(archive)
    assert restarted.held and restarted.hold_ends == gate.hold_ends
    assert abs(restarted.held_until - gate.held_until) < 1
    assert (restarted.refusals, restarted.cause, restarted.reason) == (1, "refused", BOT)
    with pytest.raises(Held):
        archive.call(restarted.fetch_video, VIDEO)

    release(archive)
    released = reloaded(archive)
    assert not released.held and released.hold_ends is None
    assert released.refusals == 1  # only a success resets the count


def test_a_restart_during_a_hold_holds_the_jobs_it_brings_back(archive):
    archive.youtube.add(VIDEO)
    runner = archive.app.state.runner
    archive.call(runner.stop)
    video = add(archive)
    refuse(archive)
    archive.sql(
        "UPDATE jobs SET status = 'running', run_after = NULL, attempts = 1 WHERE id = ?",
        (video["job_id"],),
    )
    archive.call(runner.start)
    job = archive.job(video["job_id"])
    assert job["status"] == "queued" and job["attempts"] == 0
    assert (job["state"], job["waiting_on"]) == ("waiting", "youtube")
    assert job["waits_until"] == archive.gate.hold_ends


def test_source_lookups_wait_out_a_hold_without_asking_youtube(archive):
    refuse(archive)
    calls = list(archive.youtube.calls)
    until = archive.gate.hold_ends
    for path in ("/api/subscriptions/resolve", "/api/subscriptions"):
        response = archive.client.post(path, json={"url": CHANNEL_URL})
        assert response.status_code == 503, path
        assert response.json() == {
            "detail": f"YouTube is on hold until {until}",
            "held_until": until,
        }
    assert archive.youtube.calls == calls


def test_a_video_is_previewed_and_queued_during_a_hold_without_asking_youtube(archive):
    archive.youtube.add(VIDEO, "Held Video")
    refuse(archive)
    calls = list(archive.youtube.calls)
    until = archive.gate.hold_ends

    preview = archive.client.post("/api/videos/resolve", json={"url": VIDEO})
    assert preview.status_code == 200, preview.text
    assert preview.json()["held_until"] == until
    assert preview.json()["title"] is None and preview.json()["existing"] is None

    video = add(archive)
    assert video["status"] == "queued" and video["title"] == VIDEO
    job = archive.job(video["job_id"])
    assert (job["state"], job["waiting_on"]) == ("waiting", "youtube")
    assert archive.youtube.calls == calls

    again = archive.client.post("/api/videos/resolve", json={"url": VIDEO}).json()
    assert again["existing"]["status"] == "queued" and again["held_until"] is None

    release(archive)
    archive.wait_job(video["job_id"])
    saved = archive.client.get(f"/api/videos/{video['id']}").json()
    assert saved["title"] == "Held Video" and saved["channel"]["youtube_id"] == CHANNEL_ID


def test_a_video_whose_lookup_meets_a_bot_check_is_queued_anyway(archive):
    archive.youtube.add(VIDEO)
    archive.youtube.failures[VIDEO] = Blocked(BOT)
    video = add(archive)
    assert archive.gate.held and archive.gate.refusals == 1
    assert video["status"] == "queued" and video["title"] == VIDEO
    job = archive.job(video["job_id"])
    assert (job["state"], job["waiting_on"]) == ("waiting", "youtube")


def test_the_owner_can_hold_all_youtube_work(archive):
    archive.youtube.add(VIDEO)
    runner = archive.app.state.runner
    archive.call(runner.stop)
    video = add(archive)
    hold(archive)
    archive.call(runner.start)

    gate = archive.gate
    assert 21590 < held_for(gate) <= 21600
    time.sleep(0.2)  # time enough for a worker to have taken the job
    assert downloads(archive) == []
    job = archive.job(video["job_id"])
    assert job["status"] == "queued" and job["waits_until"] == gate.hold_ends
    response = archive.client.post("/api/videos/resolve", json={"url": LOOKUP})
    assert response.json()["held_until"] == gate.hold_ends
    assert ("fetch", LOOKUP) not in archive.youtube.calls

    status = archive.client.get("/api/jobs").json()
    assert status["youtube_held_until"] == gate.hold_ends
    assert status["youtube_hold_cause"] == "asked"
    assert status["youtube_hold_reason"] is None and status["youtube_refusals"] == 0
    assert gate.refusals == 0  # the owner asked, so YouTube refused nothing

    release(archive)
    archive.wait_job(video["job_id"])


def test_a_hold_on_request_never_shortens_a_longer_one(archive):
    refuse(archive)
    gate = archive.gate
    until = gate.held_until
    hold(archive, hours=0.5)
    assert gate.held_until == until and gate.reason == BOT

    hold(archive, hours=2)
    assert gate.held_until > until and gate.reason is None and gate.refusals == 1
    assert reloaded(archive).reason is None


@pytest.mark.parametrize("hours", [0, -1, 24 * 30 + 1])
def test_a_hold_on_request_needs_a_sensible_length(archive, hours):
    response = archive.client.post("/api/jobs/hold-youtube", json={"hours": hours})
    assert response.status_code == 422
    assert not archive.gate.held


def test_a_job_retried_during_a_hold_waits_it_out(archive):
    archive.youtube.add(VIDEO)
    archive.youtube.download_failures[VIDEO] = Inaccessible("Join this channel")
    video = add(archive)
    archive.wait_job(video["job_id"], "failed")
    hold(archive)
    assert archive.client.post(f"/api/jobs/{video['job_id']}/retry").status_code == 200
    job = archive.job(video["job_id"])
    assert job["status"] == "queued" and job["waits_until"] == archive.gate.hold_ends


def test_the_api_says_why_youtube_is_on_hold(archive):
    refuse(archive)
    for path in ("/api/jobs", "/api/system"):
        status = archive.client.get(path).json()
        assert (status["youtube_hold_reason"], status["youtube_refusals"]) == (BOT, 1)
    release(archive)
    for path in ("/api/jobs", "/api/system"):
        status = archive.client.get(path).json()
        assert (status["youtube_hold_reason"], status["youtube_refusals"]) == (None, 1)


HOLD_KEYS = {
    "youtube_held_until",
    "youtube_hold_cause",
    "youtube_hold_reason",
    "youtube_refusals",
    "extras_held_until",
    "extras_hold_reason",
    "extras_refusals",
    "download_rest_until",
}


def test_both_status_endpoints_carry_the_holds_and_none_of_the_old_names(archive):
    for path in ("/api/jobs", "/api/system"):
        status = archive.client.get(path).json()
        assert HOLD_KEYS <= set(status), path
        assert not {key for key in status if "paused" in key or "pause_" in key}, path
        assert status["youtube_held_until"] is None and status["extras_held_until"] is None
    refuse(archive)
    archive.call(archive.gate._extras_refused, RATE_LIMIT)
    for path in ("/api/jobs", "/api/system"):
        status = archive.client.get(path).json()
        assert status["youtube_held_until"] == archive.gate.hold_ends
        assert status["youtube_hold_cause"] == "refused" and status["youtube_hold_reason"] == BOT
        assert status["extras_held_until"] == archive.gate.extras_hold_ends
        assert (status["extras_hold_reason"], status["extras_refusals"]) == (RATE_LIMIT, 1)
    hold(archive, hours=12)
    assert archive.client.get("/api/jobs").json()["youtube_hold_cause"] == "asked"
    assert archive.client.get("/api/jobs").json()["youtube_hold_reason"] is None


def test_channel_art_waits_for_a_hold_and_versions_do_not(archive):
    assert archive.call(archive.gate.fetch_image, AVATAR_URL) == AVATAR
    refuse(archive)
    with pytest.raises(Held):
        archive.call(archive.gate.fetch_image, AVATAR_URL)
    assert archive.youtube.calls.count(("image", AVATAR_URL)) == 1
    assert archive.gate.versions() == archive.youtube.versions()


def fail_lookups(archive, *youtube_ids: str) -> None:
    for youtube_id in youtube_ids:
        archive.youtube.failures[youtube_id] = YouTubeError("HTTP Error 503: Unavailable")
        with contextlib.suppress(YouTubeError):
            archive.call(archive.gate.fetch_video, youtube_id)


def fail_checks(archive, *channel_ids: str) -> None:
    archive.youtube.source_failure = YouTubeError("HTTP Error 503: Unavailable")
    for channel_id in channel_ids:
        with contextlib.suppress(YouTubeError):
            archive.call(archive.gate.list_entries, "channel", channel_id, "video")
    archive.youtube.source_failure = None


def test_a_run_of_different_checks_failing_holds_youtube(archive):
    channels = [f"UCfailing{n}" for n in range(pace.FAILURE_STREAK)]
    fail_checks(archive, *channels[:-1])
    assert not archive.gate.held
    fail_checks(archive, channels[-1])
    gate = archive.gate
    assert gate.held and gate.cause == "failures" and gate.refusals == 0
    assert gate.reason.startswith(f"{pace.FAILURE_STREAK} different checks in a row failed")
    assert 3590 < held_for(gate) <= 3600


def test_a_run_of_different_lookups_failing_holds_youtube(archive):
    fail_lookups(archive, *(f"lookup{n:05d}" for n in range(pace.FAILURE_STREAK)))
    assert archive.gate.held and "different lookups in a row" in archive.gate.reason


def test_one_video_failing_again_and_again_holds_nothing(archive):
    fail_lookups(archive, *[LOOKUP] * (pace.FAILURE_STREAK + 2))
    assert not archive.gate.held
    assert archive.gate.failures == {"lookup": [LOOKUP]}


def test_each_kind_of_call_keeps_its_own_run(archive):
    channels = [f"UCfailing{n}" for n in range(pace.FAILURE_STREAK)]
    fail_checks(archive, *channels[:-1])
    archive.youtube.add(VIDEO)
    archive.call(archive.gate.fetch_video, VIDEO)  # lookups work during a refusal, as checks do
    fail_checks(archive, channels[-1])
    assert archive.gate.held


def test_a_call_that_goes_through_ends_the_run_of_its_kind(archive):
    lookups = [f"lookup{n:05d}" for n in range(pace.FAILURE_STREAK * 2 - 2)]
    fail_lookups(archive, *lookups[: pace.FAILURE_STREAK - 1])
    archive.youtube.add(VIDEO)
    archive.call(archive.gate.fetch_video, VIDEO)
    assert archive.gate.failures == {}
    fail_lookups(archive, *lookups[pace.FAILURE_STREAK - 1 :])
    assert not archive.gate.held


def test_past_the_run_each_further_failure_waits_longer(archive):
    lookups = [f"lookup{n:05d}" for n in range(pace.FAILURE_STREAK + 1)]
    fail_lookups(archive, *lookups[:-1])
    assert 3590 < held_for(archive.gate) <= 3600
    release(archive)
    fail_lookups(archive, lookups[-1])
    assert 7190 < held_for(archive.gate) <= 7200
    assert archive.gate.reason.startswith(f"{pace.FAILURE_STREAK + 1} different lookups")


def test_the_run_of_failures_and_the_rests_survive_a_restart(archive, monkeypatch):
    fail_lookups(archive, *(f"lookup{n:05d}" for n in range(pace.FAILURE_STREAK - 1)))
    download_rest(archive, monkeypatch, 60.0)
    archive.call(archive.gate.finished, "download")

    gate = reloaded(archive)
    assert gate.failures == archive.gate.failures and len(gate.failures["lookup"]) == 2
    assert 55 < gate.rest_left("download") <= 61  # the first download after a restart still rests


def test_a_download_a_hold_stops_partway_waits_it_out_without_using_an_attempt(
    archive, monkeypatch
):
    archive.youtube.add(VIDEO)
    gate = archive.gate

    async def held_while_downloading(request, progress, cancelled):
        await gate.hold(3600)
        gate.check()  # what its next request to YouTube meets

    monkeypatch.setattr(archive.youtube, "download", held_while_downloading)
    job_id = add(archive)["job_id"]
    job = archive.wait(lambda: (job := archive.job(job_id))["state"] == "waiting" and job)
    assert (job["attempts"], job["waiting_on"], gate.refusals) == (0, "youtube", 0)


def test_a_refused_lookup_holds_youtube_and_queued_downloads_wait(archive):
    running, *waiting = (video["job_id"] for video in hold_queue(archive, queued=2))
    archive.youtube.failures[LOOKUP] = Blocked(BOT)
    response = archive.client.post("/api/videos/resolve", json={"url": LOOKUP})

    gate = archive.gate
    assert response.json()["held_until"] == gate.hold_ends
    assert gate.held and 3590 < held_for(gate) <= 3600
    for job_id in waiting:
        job = archive.job(job_id)
        assert job["status"] == "queued" and job["waits_until"] == gate.hold_ends
    assert archive.job(running)["status"] == "running"

    archive.youtube.hold.clear()
    archive.wait_job(running)
    time.sleep(0.2)  # time enough for the worker to have moved on to the next job
    assert downloads(archive) == [VIDEO]
    assert [archive.job(job_id)["status"] for job_id in waiting] == ["queued", "queued"]
    assert gate.refusals == 1  # that download began before the refusal, so it proves nothing


def test_a_check_stops_at_its_next_call_once_youtube_is_on_hold(archive, monkeypatch):
    seed_tab(archive, "video", ids("vid", 1))
    seed_tab(archive, "short", ids("sho", 1))
    sub = subscribe(archive, content_types=["video", "short"], enabled=False)
    gate = archive.gate
    archive.youtube.failures[LOOKUP] = Blocked(BOT)
    listed = archive.youtube.list_entries

    async def list_then_meet_a_bot_check_elsewhere(*args, **kwargs):
        listing = await listed(*args, **kwargs)
        with contextlib.suppress(Blocked):
            await gate.fetch_video(LOOKUP)
        return listing

    monkeypatch.setattr(archive.youtube, "list_entries", list_then_meet_a_bot_check_elsewhere)
    queued = archive.client.post(f"/api/subscriptions/{sub['id']}/check").json()
    job = archive.wait(lambda: (job := archive.job(queued["job_id"]))["state"] == "waiting" and job)

    assert job["status"] == "queued" and job["waits_until"] == gate.hold_ends
    assert job["attempts"] == 0 and job["waiting_on"] == "youtube"
    assert archive.client.get("/api/jobs").json()["counts"]["waiting"] == 1
    assert [call[2] for call in archive.youtube.calls if call[0] == "list"] == ["video"]


def test_checks_wait_out_a_hold_but_scans_still_run(archive):
    sub = subscribe(archive)
    runner = archive.app.state.runner
    hold(archive, hours=0.2)
    queued = archive.client.post(f"/api/subscriptions/{sub['id']}/check").json()
    scan = archive.client.post("/api/library/rescan").json()
    archive.wait_job(scan["job_id"])
    job = archive.job(queued["job_id"])
    assert job["status"] == "queued" and job["state"] == "waiting"
    assert archive.call(runner.queue_due_checks) == 0


def test_downloads_rest_between_one_another(archive, monkeypatch):
    download_rest(archive, monkeypatch, 1.0)
    one_at_a_time(archive)
    for youtube_id in IDS[:2]:
        archive.youtube.add(youtube_id)
    first, second = (add(archive, youtube_id) for youtube_id in IDS[:2])
    archive.wait_job(first["job_id"])
    assert archive.job(second["job_id"])["status"] == "queued"  # the worker is resting
    archive.wait_job(second["job_id"])


def test_the_api_says_when_a_rest_ends(archive, monkeypatch):
    download_rest(archive, monkeypatch, 60.0)
    archive.youtube.add(VIDEO)
    assert archive.client.get("/api/jobs").json()["download_rest_until"] is None

    archive.wait_job(add(archive)["job_id"])
    ends = archive.client.get("/api/jobs").json()["download_rest_until"]
    assert 55 < (parse_time(ends) - utcnow()).total_seconds() <= 62
    assert archive.client.get("/api/system").json()["download_rest_until"] == ends


def test_rest_holds_back_every_worker_not_only_the_one_that_ran(archive, monkeypatch):
    download_rest(archive, monkeypatch, 1.0)
    assert (
        archive.client.put("/api/settings", json={"max_concurrent_downloads": 2}).status_code == 200
    )
    archive.youtube.hold.set()  # the first download stays under way
    for youtube_id in IDS[:2]:
        archive.youtube.add(youtube_id)
    before = time.monotonic()
    first, second = (add(archive, youtube_id) for youtube_id in IDS[:2])
    archive.wait_job(first["job_id"], "running")

    time.sleep(0.4)  # the second worker is idle, but the rest since the first began isn't over
    waiting = archive.job(second["job_id"])
    assert (waiting["status"], waiting["state"], waiting["waiting_on"]) == (
        "queued",
        "queued",
        None,
    )

    archive.wait_job(second["job_id"], "running")
    assert time.monotonic() - before >= 1.0
    archive.youtube.hold.clear()
    for video in (first, second):
        archive.wait_job(video["job_id"])


def test_checks_rest_between_one_another(archive, monkeypatch):
    monkeypatch.setattr(pace, "REST", {**pace.REST, "check": (1.0, 1.0)})
    before = time.monotonic()
    for url in (CHANNEL_URL, PLAYLIST_URL):
        assert archive.client.post("/api/subscriptions", json={"url": url}).status_code == 201
    first, second = sorted(job["id"] for job in archive.jobs(kind="check"))
    archive.wait_job(first)
    assert archive.job(second)["status"] == "queued"  # resting, not running
    archive.wait_job(second)
    assert time.monotonic() - before >= 1.0


def test_a_check_resting_does_not_hold_up_a_scan(archive, monkeypatch):
    monkeypatch.setattr(pace, "REST", {**pace.REST, "check": (60.0, 60.0)})
    sub = subscribe(archive)
    queued = archive.client.post(f"/api/subscriptions/{sub['id']}/check").json()
    scan = archive.client.post("/api/library/rescan").json()
    archive.wait_job(scan["job_id"])
    assert archive.job(queued["job_id"])["state"] == "queued"


def test_failures_that_say_what_is_wrong_do_not_count_toward_a_streak(archive):
    wrong = [Unavailable("Private video"), Inaccessible("Join this channel to get access")]
    failing = [f"specific{n:03d}" for n in range(pace.FAILURE_STREAK + 3)]
    for number, youtube_id in enumerate(failing):
        archive.youtube.add(youtube_id)
        archive.youtube.download_failures[youtube_id] = wrong[number % 2]
    upcoming = ["premiere001", "premiere002"]
    for youtube_id in upcoming:
        archive.youtube.add(youtube_id, live_status="is_upcoming")
    queue_stopped(archive, [*failing, *upcoming])
    archive.wait(lambda: len(downloads(archive)) == len(failing) + len(upcoming))
    time.sleep(0.2)  # time enough for the worker to have moved on to another job
    assert not archive.gate.held and archive.gate.refusals == 0


def test_the_rest_runs_from_when_a_download_finishes_not_only_from_when_it_began(
    archive, monkeypatch
):
    download_rest(archive, monkeypatch, 1.0)
    one_at_a_time(archive)
    for youtube_id in IDS[:2]:
        archive.youtube.add(youtube_id)
    archive.youtube.hold.set()
    first, second = (add(archive, youtube_id) for youtube_id in IDS[:2])
    archive.wait_job(first["job_id"], "running")
    time.sleep(1.3)  # the first outlasts the rest that began with it
    archive.youtube.hold.clear()
    archive.wait_job(first["job_id"])
    time.sleep(0.5)  # a rest counted from the start alone would be long over by now
    assert archive.job(second["job_id"])["status"] == "queued"
    archive.wait_job(second["job_id"])


def test_workers_that_look_for_a_job_in_the_same_moment_cannot_both_start_one(archive, monkeypatch):
    download_rest(archive, monkeypatch, 60.0)
    runner = archive.app.state.runner
    archive.call(runner.stop)
    assert (
        archive.client.put("/api/settings", json={"max_concurrent_downloads": 3}).status_code == 200
    )
    for youtube_id in IDS:
        archive.youtube.add(youtube_id)
        add(archive, youtube_id)
    archive.youtube.hold.set()
    archive.call(runner.start)  # all three workers reach for a job together

    archive.wait(lambda: archive.client.get("/api/jobs").json()["counts"]["running"])
    time.sleep(0.5)  # long enough for the others to have started too, if they could
    counts = archive.client.get("/api/jobs").json()["counts"]
    assert (counts["running"], counts["queued"]) == (1, 2)
    assert len(downloads(archive)) == 1


def test_downloads_rest_about_an_hour_by_default(archive, monkeypatch):
    monkeypatch.setattr(pace, "DOWNLOAD_REST_SPREAD", (0.75, 1.25))
    assert archive.client.get("/api/settings").json()["download_interval_minutes"] == 60
    assert archive.call(archive.gate.rest_range, "download") == (2700.0, 4500.0)
    assert archive.call(archive.gate.rest_range, "extras") == (2700.0, 4500.0)
    archive.call(archive.gate.finished, "download")
    assert 2690 < archive.gate.rest_left("download") <= 4500
    assert archive.gate.rest_ends("extras") == archive.gate.rest_ends("download")


def test_a_shorter_download_interval_cuts_a_rest_already_running(archive, monkeypatch):
    monkeypatch.setattr(pace, "DOWNLOAD_REST_SPREAD", (1.0, 1.0))
    archive.call(archive.gate.finished, "download")
    assert 3590 < archive.gate.rest_left("download") <= 3600
    response = archive.client.put("/api/settings", json={"download_interval_minutes": 3})
    assert response.status_code == 200, response.text
    assert 170 < archive.gate.rest_left("download") <= 180
    archive.client.put("/api/settings", json={"download_interval_minutes": 240})
    assert archive.gate.rest_left("download") <= 180  # a longer interval waits for the next rest
    assert reloaded(archive).rest_left("download") <= 181  # saved to the second, rounded up


@pytest.mark.parametrize("minutes", [0, 1441])
def test_the_download_interval_needs_a_sensible_length(archive, minutes):
    response = archive.client.put("/api/settings", json={"download_interval_minutes": minutes})
    assert response.status_code == 422
