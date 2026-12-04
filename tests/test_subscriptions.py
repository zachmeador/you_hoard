"""Subscriptions keep an inventory; download policies decide what gets archived."""

import asyncio
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import jobs
from app.checks import apply_policy
from app.db import iso, later, parse_time, utcnow
from app.youtube import YouTubeError
from tests.fake_youtube import CHANNEL_ID, OTHER_CHANNEL_ID, PLAYLIST_ID

CHANNEL_URL = "https://www.youtube.com/@fixture"
PLAYLIST_URL = f"https://www.youtube.com/playlist?list={PLAYLIST_ID}"


def ids(prefix: str, count: int) -> list[str]:
    return [f"{prefix}{index:0>{11 - len(prefix)}}" for index in range(count)]


def subscribe(archive, url=CHANNEL_URL, **fields):
    response = archive.client.post("/api/subscriptions", json={"url": url, **fields})
    assert response.status_code == 201, response.text
    sub = response.json()
    archive.wait_idle()
    return archive.client.get(f"/api/subscriptions/{sub['id']}").json()


def check(archive, sub, full=False):
    response = archive.client.post(f"/api/subscriptions/{sub['id']}/check", json={"full": full})
    assert response.status_code == 202
    archive.wait_job(response.json()["job_id"])
    archive.wait_idle()
    return archive.client.get(f"/api/subscriptions/{sub['id']}").json()


def library(archive, **params):
    response = archive.client.get("/api/videos", params={"per_page": 200, **params})
    return {video["youtube_id"]: video for video in response.json()["items"]}


def seed_tab(archive, tab: str, youtube_ids: list[str]) -> None:
    for youtube_id in youtube_ids:
        archive.youtube.add(youtube_id)
    archive.youtube.tabs[tab] = youtube_ids


def test_new_policy_inventories_everything_but_only_archives_later_uploads(archive):
    old = ids("old", 30)
    seed_tab(archive, "video", old)
    sub = subscribe(archive)
    assert sub["kind"] == "channel" and sub["channel"]["youtube_id"] == CHANNEL_ID
    assert sub["url"] == f"https://www.youtube.com/channel/{CHANNEL_ID}"
    assert sub["counts"]["entries"] == 30 and sub["counts"]["not_selected"] == 30
    assert sub["last_check"]["result"] == {
        "listed": 30,
        "new_entries": 0,
        "removed": 0,
        "queued": 0,
        "full": True,
    }
    assert library(archive) == {}

    fresh = ids("new", 2)
    seed_tab(archive, "video", fresh + old)
    sub = check(archive, sub)
    result = sub["last_check"]["result"]
    assert result["full"] is False and result["new_entries"] == 2 and result["queued"] == 2
    assert result["listed"] < 32  # stopped after reaching known uploads
    assert set(library(archive)) == set(fresh)
    assert sub["counts"]["archived"] == 2


def test_recent_and_all_policies_select_from_the_first_listing(archive):
    seed_tab(archive, "video", ids("vid", 5))
    seed_tab(archive, "short", ids("sho", 4))
    sub = subscribe(
        archive, content_types=["video", "short"], download_policy="recent", recent_count=2
    )
    videos = library(archive)
    assert set(videos) == {*ids("vid", 2), *ids("sho", 2)}
    assert {videos[i]["video_type"] for i in ids("sho", 2)} == {"short"}
    tabs = {call[2] for call in archive.youtube.calls if call[0] == "list"}
    assert tabs == {"video", "short"}

    updated = archive.client.patch(
        f"/api/subscriptions/{sub['id']}", json={"download_policy": "all"}
    )
    assert updated.status_code == 200
    archive.wait_idle()
    assert len(library(archive)) == 9


def test_checks_never_requeue_removed_or_failed_videos(archive):
    seed_tab(archive, "video", ids("vid", 2))
    archive.youtube.download_failures[ids("vid", 2)[1]] = RuntimeError("ffmpeg exploded")
    sub = subscribe(archive, download_policy="all")
    videos = library(archive)
    archived, failed = ids("vid", 2)
    assert videos[archived]["status"] == "archived" and videos[failed]["status"] == "failed"
    assert archive.client.delete(f"/api/videos/{videos[archived]['id']}").status_code == 200
    downloads = sum(1 for call in archive.youtube.calls if call[0] == "download")
    check(archive, sub, full=True)
    assert sum(1 for call in archive.youtube.calls if call[0] == "download") == downloads


def test_playlists_take_every_entry_and_resolve_uploaders_on_download(archive):
    first, second = ids("pla", 2)
    archive.youtube.add(first)
    archive.youtube.add(second, channel_id=OTHER_CHANNEL_ID, channel="Someone Else")
    archive.youtube.playlist = [first, second]
    sub = subscribe(archive, PLAYLIST_URL, download_policy="all")
    assert sub["kind"] == "playlist" and sub["owner_name"] == "Playlist Owner"
    assert sub["channel"] is None
    videos = library(archive)
    assert {videos[first]["channel"]["youtube_id"], videos[second]["channel"]["youtube_id"]} == {
        CHANNEL_ID,
        OTHER_CHANNEL_ID,
    }
    channels = archive.client.get("/api/channels").json()["items"]
    assert {channel["name"] for channel in channels} == {"Fixture Channel", "Someone Else"}


def test_full_rescan_marks_entries_gone_from_the_source(archive):
    seed_tab(archive, "video", ids("vid", 3))
    sub = subscribe(archive)
    archive.youtube.tabs["video"] = ids("vid", 3)[1:]
    sub = check(archive, sub, full=True)
    assert sub["counts"]["removed"] == 1
    entries = archive.client.get(f"/api/subscriptions/{sub['id']}/entries").json()["items"]
    assert [entry["removed_at"] is not None for entry in entries] == [False, False, True]


def test_inventory_entries_can_be_downloaded_one_at_a_time(archive):
    seed_tab(archive, "video", ids("vid", 3))
    sub = subscribe(archive)
    url = f"/api/subscriptions/{sub['id']}/entries"
    entries = archive.client.get(url, params={"status": "not_selected"}).json()
    assert entries["total"] == 3
    target = entries["items"][2]["youtube_id"]
    queued = archive.client.post(f"{url}/{target}/download")
    assert queued.status_code == 200
    archive.wait_job(queued.json()["job_id"])
    archived = archive.client.get(url, params={"status": "archived"}).json()["items"]
    assert [entry["youtube_id"] for entry in archived] == [target]
    assert archive.client.post(f"{url}/{target}/download").status_code == 409


def test_inventory_entries_carry_their_pending_download(archive):
    running, paused, waiting = ids("pend", 3)
    seed_tab(archive, "video", [running, paused, waiting])
    sub = subscribe(archive)
    url = f"/api/subscriptions/{sub['id']}/entries"
    archive.youtube.hold.set()
    archive.client.put("/api/settings", json={"max_concurrent_downloads": 1})
    jobs = {
        youtube_id: archive.client.post(f"{url}/{youtube_id}/download").json()["job_id"]
        for youtube_id in (running, paused, waiting)
    }
    archive.wait_job(jobs[running], "running")
    archive.client.post("/api/jobs/pause", json={"ids": [jobs[paused]]})
    later = "2099-01-01T00:00:00Z"
    archive.sql("UPDATE jobs SET run_after = ? WHERE id = ?", (later, jobs[waiting]))

    entries = {entry["youtube_id"]: entry for entry in archive.client.get(url).json()["items"]}
    assert entries[running]["job"]["state"] == "running"
    held = {
        "state": "paused",
        "reason": None,
        "pause_reason": "asked",
        "waiting_on": None,
        "waits_until": None,
        "attempts": 0,
        "max_attempts": 4,
        "error": None,
    }
    assert entries[paused]["status"] == "queued" and entries[paused]["job"] == held
    assert entries[waiting]["job"]["state"] == "waiting"
    assert entries[waiting]["job"]["waits_until"] == later


def test_adding_a_tab_lists_it_and_removing_a_subscription_keeps_videos(archive):
    seed_tab(archive, "video", ids("vid", 1))
    seed_tab(archive, "live", ids("liv", 1))
    sub = subscribe(archive, download_policy="all")
    assert set(library(archive)) == set(ids("vid", 1))
    patched = archive.client.patch(
        f"/api/subscriptions/{sub['id']}", json={"content_types": ["video", "live"]}
    )
    assert patched.status_code == 200
    archive.wait_idle()
    assert library(archive)[ids("liv", 1)[0]]["video_type"] == "live"
    assert archive.client.delete(f"/api/subscriptions/{sub['id']}").status_code == 200
    assert len(library(archive)) == 2
    assert archive.client.get("/api/subscriptions").json()["items"] == []


def test_resolve_create_and_validation(archive):
    client = archive.client
    resolved = client.post("/api/subscriptions/resolve", json={"url": CHANNEL_URL + "/videos"})
    assert resolved.json()["existing_subscription_id"] is None
    assert resolved.json()["channel_handle"] == "@fixture"
    assert resolved.json()["subscriber_count"] == 1234
    sub = subscribe(archive, enabled=False)
    assert sub["next_check_at"] is None and sub["last_check"] is None
    again = client.post("/api/subscriptions/resolve", json={"url": CHANNEL_URL}).json()
    assert again["existing_subscription_id"] == sub["id"]
    assert client.post("/api/subscriptions", json={"url": CHANNEL_URL}).status_code == 409
    assert (
        client.post("/api/subscriptions/resolve", json={"url": "https://youtu.be/x"}).status_code
        == 422
    )
    bad = client.patch(f"/api/subscriptions/{sub['id']}", json={"content_types": []})
    assert bad.status_code == 422
    assert (
        client.patch(f"/api/subscriptions/{sub['id']}", json={"enabled": None}).status_code == 422
    )
    defaults = client.patch(f"/api/subscriptions/{sub['id']}", json={"quality": "720p"}).json()
    assert defaults["quality"] == "720p"
    cleared = client.patch(f"/api/subscriptions/{sub['id']}", json={"quality": None}).json()
    assert cleared["quality"] is None


def test_scheduler_queues_due_checks_and_reschedules(archive):
    seed_tab(archive, "video", ids("vid", 1))
    sub = subscribe(archive, check_interval_hours=24)
    archive.sql("UPDATE subscriptions SET next_check_at = '2000-01-01T00:00:00Z'")
    assert archive.call(archive.app.state.runner.queue_due_checks) == 1
    archive.wait_idle()
    current = archive.client.get(f"/api/subscriptions/{sub['id']}").json()
    assert current["next_check_at"] > "2001"
    assert archive.call(archive.app.state.runner.queue_due_checks) == 0


def test_streams_that_air_after_subscribing_count_as_new(archive):
    stream = ids("liv", 1)[0]
    archive.youtube.add(stream, live_status="is_upcoming")
    archive.youtube.tabs["live"] = [stream]
    sub = subscribe(archive, content_types=["live"])
    assert library(archive) == {}
    archive.youtube.videos[stream].live_status = "was_live"
    check(archive, sub)
    assert library(archive)[stream]["status"] == "archived"


def test_inventory_entries_carry_views_and_the_uploader(archive):
    first, second = ids("pla", 2)
    archive.youtube.add(first, view_count=1500)
    archive.youtube.add(second, channel_id=OTHER_CHANNEL_ID, channel="Someone Else", view_count=77)
    archive.youtube.playlist = [first, second]
    sub = subscribe(archive, PLAYLIST_URL)
    url = f"/api/subscriptions/{sub['id']}/entries"

    def inventory():
        items = archive.client.get(url).json()["items"]
        return [(e["youtube_id"], e["channel_name"], e["view_count"]) for e in items]

    assert inventory() == [(first, "Fixture Channel", 1500), (second, "Someone Else", 77)]
    archive.youtube.videos[second].view_count = 90
    check(archive, sub)
    assert inventory() == [(first, "Fixture Channel", 1500), (second, "Someone Else", 90)]


def test_channel_inventories_show_views_under_the_channels_own_name(archive):
    seed_tab(archive, "video", ids("vid", 2))
    archive.youtube.videos[ids("vid", 2)[0]].view_count = 4200
    sub = subscribe(archive)
    entries = archive.client.get(f"/api/subscriptions/{sub['id']}/entries").json()["items"]
    assert [(e["channel_name"], e["view_count"]) for e in entries] == [
        ("Fixture Channel", 4200),
        ("Fixture Channel", 1000),
    ]


def test_queued_playlist_videos_show_their_channel_before_they_download(archive):
    first = ids("pla", 1)[0]
    archive.youtube.add(first, channel_id=OTHER_CHANNEL_ID, channel="Someone Else")
    archive.youtube.playlist = [first]
    sub = subscribe(archive, PLAYLIST_URL)
    runner = archive.app.state.runner
    archive.call(runner.stop)
    queued = archive.client.post(f"/api/subscriptions/{sub['id']}/entries/{first}/download").json()
    video = archive.client.get(f"/api/videos/{queued['video_id']}").json()
    assert video["status"] == "queued"
    assert video["channel"]["name"] == "Someone Else"
    assert video["channel"]["youtube_id"] == OTHER_CHANNEL_ID
    archive.call(runner.start)
    archive.wait_job(queued["job_id"])


def test_playlist_downloads_queued_by_policy_also_know_their_channel(archive):
    first = ids("pla", 1)[0]
    archive.youtube.add(first, channel_id=OTHER_CHANNEL_ID, channel="Someone Else")
    archive.youtube.playlist = [first]
    archive.youtube.hold.set()
    response = archive.client.post(
        "/api/subscriptions", json={"url": PLAYLIST_URL, "download_policy": "all"}
    )
    assert response.status_code == 201
    videos = archive.wait(lambda: archive.client.get("/api/videos").json()["items"])
    assert videos[0]["status"] in ("queued", "downloading")
    assert videos[0]["channel"]["name"] == "Someone Else"
    archive.youtube.hold.clear()
    archive.wait_idle()


@pytest.mark.parametrize(
    "change", [{"download_policy": "none"}, {"enabled": False}], ids=["policy", "disabled"]
)
def test_switching_a_subscription_off_pauses_what_its_policy_queued(archive, change):
    videos = ids("vid", 3)
    seed_tab(archive, "video", videos)
    sub = subscribe(archive)
    path = f"/api/subscriptions/{sub['id']}"
    runner = archive.app.state.runner
    archive.call(runner.stop)
    response = archive.client.patch(path, json={"download_policy": "recent", "recent_count": 2})
    assert response.status_code == 200
    asked = archive.client.post(f"{path}/entries/{videos[2]}/download").json()["job_id"]

    assert archive.client.patch(path, json=change).status_code == 200
    jobs = {job["id"]: job["status"] for job in archive.jobs(kind="download")}
    assert jobs.pop(asked) == "queued"  # asked for by hand, so it stays
    assert list(jobs.values()) == ["paused", "paused"]

    archive.call(runner.start)
    archive.wait_job(asked)
    assert [job["id"] for job in archive.jobs(status="paused")] == sorted(jobs)


def test_a_later_edit_leaves_alone_a_job_resumed_by_hand(archive):
    videos = ids("vid", 1)
    seed_tab(archive, "video", videos)
    sub = subscribe(archive)
    path = f"/api/subscriptions/{sub['id']}"
    runner = archive.app.state.runner
    archive.call(runner.stop)
    archive.client.patch(path, json={"download_policy": "all"})
    archive.client.patch(path, json={"download_policy": "none"})
    job = archive.jobs(kind="download")[0]
    assert job["status"] == "paused"
    assert archive.client.post(f"/api/jobs/{job['id']}/resume").status_code == 200

    assert archive.client.patch(path, json={"check_interval_hours": 12}).status_code == 200
    assert archive.job(job["id"])["status"] == "queued"
    archive.call(runner.start)


SWITCHES = [
    ({"enabled": False}, {"enabled": True}),
    ({"download_policy": "none"}, {"download_policy": "recent"}),
]
SWITCH_IDS = ["disabled", "policy"]


def queued_by_policy_and_by_hand(archive):
    """A subscription whose policy queued two downloads and whose owner paused a third by hand and
    asked for a fourth. Returns its path and the jobs: paused by hand, by policy, asked for."""
    videos = ids("vid", 4)
    seed_tab(archive, "video", videos)
    sub = subscribe(archive)
    path = f"/api/subscriptions/{sub['id']}"
    archive.call(archive.app.state.runner.stop)
    patched = archive.client.patch(path, json={"download_policy": "recent", "recent_count": 3})
    assert patched.status_code == 200
    asked = archive.client.post(f"{path}/entries/{videos[3]}/download").json()["job_id"]
    downloads = sorted(job["id"] for job in archive.jobs(kind="download") if job["id"] != asked)
    by_hand, *by_policy = downloads
    assert len(by_policy) == 2
    assert archive.client.post(f"/api/jobs/{by_hand}/pause").status_code == 200
    return path, by_hand, by_policy, asked


def statuses(archive, *job_ids):
    return [archive.job(job_id)["status"] for job_id in job_ids]


@pytest.mark.parametrize(("off", "on"), SWITCHES, ids=SWITCH_IDS)
def test_switching_a_subscription_back_on_resumes_exactly_what_switching_it_off_paused(
    archive, off, on
):
    path, by_hand, by_policy, asked = queued_by_policy_and_by_hand(archive)
    assert archive.client.patch(path, json=off).status_code == 200
    assert statuses(archive, by_hand, *by_policy, asked) == ["paused"] * 3 + ["queued"]

    assert archive.client.patch(path, json=on).status_code == 200
    # Only the downloads switching off paused come back: the owner's hold and ask are untouched.
    assert statuses(archive, by_hand, *by_policy, asked) == ["paused", "queued", "queued", "queued"]


@pytest.mark.parametrize(("off", "on"), SWITCHES, ids=SWITCH_IDS)
def test_switching_a_subscription_off_says_why_it_paused_what_it_paused(archive, off, on):
    path, by_hand, by_policy, asked = queued_by_policy_and_by_hand(archive)
    assert archive.client.patch(path, json=off).status_code == 200
    reasons = [archive.job(job_id)["pause_reason"] for job_id in (by_hand, *by_policy, asked)]
    assert reasons == ["asked", "subscription_off", "subscription_off", None]
    assert {archive.job(job_id)["reason"] for job_id in (by_hand, *by_policy, asked)} == {None}

    assert archive.client.patch(path, json=on).status_code == 200
    reasons = [archive.job(job_id)["pause_reason"] for job_id in (by_hand, *by_policy, asked)]
    assert reasons == ["asked", None, None, None]


def test_one_patch_that_disables_a_subscription_and_widens_its_selection_queues_nothing(archive):
    seed_tab(archive, "video", ids("vid", 3))
    sub = subscribe(archive)
    path = f"/api/subscriptions/{sub['id']}"
    changed = archive.client.patch(path, json={"enabled": False, "download_policy": "all"})
    assert changed.status_code == 200
    archive.wait_idle()
    assert archive.jobs(kind="download") == [] and library(archive) == {}
    entries = archive.client.get(f"{path}/entries").json()["items"]
    assert {entry["skip_reason"] for entry in entries} == {"subscription_off"}


def test_a_check_that_finishes_after_the_subscription_was_disabled_queues_nothing(
    archive, monkeypatch
):
    seed_tab(archive, "video", [])
    sub = subscribe(archive, download_policy="all")
    seed_tab(archive, "video", ids("new", 2))
    release = threading.Event()
    listed = archive.youtube.list_entries

    async def list_when_released(*args, **kwargs):
        while not release.is_set():
            await asyncio.sleep(0.01)
        return await listed(*args, **kwargs)

    monkeypatch.setattr(archive.youtube, "list_entries", list_when_released)
    queued = archive.client.post(f"/api/subscriptions/{sub['id']}/check").json()
    archive.wait_job(queued["job_id"], "running")
    assert (
        archive.client.patch(f"/api/subscriptions/{sub['id']}", json={"enabled": False}).status_code
        == 200
    )
    release.set()

    finished = archive.wait_job(queued["job_id"])
    assert finished["result"]["new_entries"] == 2 and finished["result"]["queued"] == 0
    assert archive.jobs(kind="download") == [] and library(archive) == {}


def test_apply_policy_queues_nothing_for_a_disabled_subscription_whoever_asks(archive):
    seed_tab(archive, "video", ids("vid", 3))
    sub = subscribe(archive, download_policy="none")
    archive.sql("UPDATE subscriptions SET download_policy = 'all', enabled = 0")
    runner = archive.app.state.runner

    async def apply() -> int:
        async with archive.app.state.db.transaction() as conn:
            return await apply_policy(runner, conn, sub["id"], actor="app")

    assert archive.call(apply) == 0
    archive.sql("UPDATE subscriptions SET enabled = 1")
    assert archive.call(apply) == 3


def test_a_long_hold_leaves_each_checks_next_time_on_its_own_rhythm(archive, monkeypatch):
    # No jitter, in the scheduler only: the gate draws its rests from the same module.
    monkeypatch.setattr(jobs, "random", SimpleNamespace(uniform=lambda low, high: 1.0))
    seed_tab(archive, "video", ids("vid", 1))
    first = subscribe(archive, check_interval_hours=6)
    playlist = ids("pla", 1)
    archive.youtube.add(playlist[0])
    archive.youtube.playlist = playlist
    second = subscribe(archive, PLAYLIST_URL, check_interval_hours=6)
    # Two checks fell due long ago, an hour apart, as after a long hold.
    stale = {first["id"]: later(hours=-50), second["id"]: later(hours=-49)}
    for subscription_id, moment in stale.items():
        archive.sql(
            "UPDATE subscriptions SET next_check_at = ? WHERE id = ?", (moment, subscription_id)
        )

    assert archive.call(archive.app.state.runner.queue_due_checks) == 2
    archive.wait_idle()
    for subscription_id, previous in stale.items():
        row = archive.sql(
            "SELECT next_check_at FROM subscriptions WHERE id = ?", (subscription_id,)
        )
        advanced = parse_time(row[0]["next_check_at"]) - parse_time(previous)
        # The nearest of its own six-hour steps after now, not six hours from now.
        assert advanced == timedelta(hours=54)
        assert utcnow() < parse_time(row[0]["next_check_at"]) <= utcnow() + timedelta(hours=6)


def test_jitter_keeps_a_checks_next_time_within_a_tenth_of_its_interval():
    previous = iso(utcnow() - timedelta(hours=1))
    slack = timedelta(seconds=5)
    for _ in range(50):
        moment = parse_time(jobs.next_check(previous, 6))
        assert utcnow() + timedelta(hours=4.4) - slack <= moment
        assert moment <= utcnow() + timedelta(hours=5.6) + slack


def test_switching_off_and_on_a_download_waiting_out_a_retry_brings_back_the_retry(archive):
    video = ids("vid", 1)[0]
    seed_tab(archive, "video", [video])
    archive.youtube.download_failures[video] = YouTubeError("HTTP Error 503: Service Unavailable")
    sub = subscribe(archive, download_policy="none")
    path = f"/api/subscriptions/{sub['id']}"
    assert archive.client.patch(path, json={"download_policy": "all"}).status_code == 200
    (job,) = [job["id"] for job in archive.wait(lambda: archive.jobs(kind="download"))]
    archive.wait(lambda: archive.job(job)["state"] == "waiting")

    assert archive.client.patch(path, json={"enabled": False}).status_code == 200
    paused = archive.job(job)
    assert (paused["status"], paused["reason"], paused["pause_reason"]) == (
        "paused",
        "retry",
        "subscription_off",
    )
    assert archive.client.patch(path, json={"enabled": True}).status_code == 200
    resumed = archive.job(job)
    assert (resumed["state"], resumed["reason"], resumed["waiting_on"]) == (
        "waiting",
        "retry",
        "retry",
    )
    assert resumed["pause_reason"] is None


def test_asking_for_a_queued_download_by_hand_takes_it_out_of_the_policys_hands(archive):
    videos = ids("vid", 3)
    seed_tab(archive, "video", videos)
    sub = subscribe(archive, download_policy="none")
    archive.call(archive.app.state.runner.stop)
    path = f"/api/subscriptions/{sub['id']}"
    assert archive.client.patch(path, json={"download_policy": "all"}).status_code == 200
    by_policy = {job["video"]["youtube_id"]: job["id"] for job in archive.jobs(kind="download")}
    assert {archive.job(job_id)["origin"] for job_id in by_policy.values()} == {"policy"}

    asked = archive.client.post(f"{path}/entries/{videos[0]}/download").json()["job_id"]
    assert asked == by_policy[videos[0]]  # the same job: one active download per video
    assert archive.job(asked)["origin"] == "user"

    assert archive.client.patch(path, json={"enabled": False}).status_code == 200
    assert archive.job(asked)["status"] == "queued"
    assert [archive.job(by_policy[video])["status"] for video in videos[1:]] == ["paused"] * 2
    assert archive.client.patch(path, json={"enabled": True}).status_code == 200
    assert [archive.job(job_id)["status"] for job_id in by_policy.values()] == ["queued"] * 3
