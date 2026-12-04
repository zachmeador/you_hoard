-- Rules derived from the tables. Database.migrate() drops every view and runs this file at each
-- start, after the migrations, so changing a rule needs no migration.

-- Where each job stands, and the one place waiting is decided. A queued job is waiting while
-- something holds it back, and ready ('queued') otherwise. waiting_on says what it waits for:
--   youtube    YouTube is on hold (downloads, checks and extras jobs)
--   extras     subtitles are on hold (extras jobs)
--   retry      its own run_after is ahead: a retry
--   premiere   its own run_after is ahead and the video hasn't aired
--   downloads  an extras job, with nothing else in its way, while some download is running or
--              ready to; the hold a refused subtitle starts would stop or hold up the download.
--              An owner-paused download doesn't count, nor does the hold on YouTube: a job it
--              holds back already shows as youtube.
-- wait_ends is when it ends, the latest of the timed ones, and names waiting_on (a tie goes to
-- youtube, then extras, then the job's own); it is NULL unless one of those holds, and for
-- downloads. The holds and the time are read with scalar subqueries, which run once per
-- statement, rather than joined, so the views built on this one still flatten into their callers.
CREATE VIEW job_state AS
SELECT
    t.*,
    CASE WHEN t.timed_on IS NOT NULL OR t.behind_downloads THEN 'waiting' ELSE t.status END
        AS state,
    coalesce(t.timed_on, CASE WHEN t.behind_downloads THEN 'downloads' END) AS waiting_on
FROM (
    SELECT
        w.*,
        CASE
            WHEN w.wait_ends IS NULL THEN NULL
            WHEN w.wait_ends = w.youtube_ends THEN 'youtube'
            WHEN w.wait_ends = w.extras_ends THEN 'extras'
            WHEN w.reason = 'premiere' THEN 'premiere'
            ELSE 'retry'
        END AS timed_on,
        w.status = 'queued' AND w.wait_ends IS NULL AND w.kind = 'extras' AND EXISTS (
            SELECT 1 FROM jobs d
            WHERE d.kind = 'download'
              AND (d.status = 'running'
                   OR (d.status = 'queued'
                       AND coalesce(d.run_after, '') <= (SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))))
        ) AS behind_downloads
    FROM (
        SELECT
            h.*,
            nullif(max(coalesce(h.youtube_ends, ''), coalesce(h.extras_ends, ''),
                       coalesce(h.own_ends, '')), '') AS wait_ends
        FROM (
            SELECT
                j.*,
                CASE WHEN j.status = 'queued' AND j.kind IN ('download', 'check', 'extras') THEN (
                    SELECT held_until FROM youtube_hold
                    WHERE held_until > (SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                ) END AS youtube_ends,
                CASE WHEN j.status = 'queued' AND j.kind = 'extras' THEN (
                    SELECT extras_held_until FROM youtube_hold
                    WHERE extras_held_until > (SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                ) END AS extras_ends,
                CASE WHEN j.status = 'queued'
                    AND j.run_after > (SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                    THEN j.run_after END AS own_ends
            FROM jobs j
        ) h
    ) w
) t;

-- Status is derived: durable facts on the video, transient work from its latest download job.
CREATE VIEW video_status AS
SELECT
    v.id AS video_id,
    j.id AS job_id,
    j.status AS job_status,
    j.state AS job_state,
    j.reason AS job_reason,
    j.pause_reason AS job_pause_reason,
    j.waiting_on AS job_waiting_on,
    j.wait_ends AS job_waits_until,
    j.error AS job_error,
    j.attempts AS job_attempts,
    CASE
        WHEN v.media_path IS NOT NULL THEN 'archived'
        WHEN j.status = 'running' THEN 'downloading'
        WHEN j.status IN ('queued', 'paused') THEN 'queued'
        WHEN v.deleted_at IS NOT NULL THEN 'deleted'
        WHEN j.status = 'failed' THEN 'failed'
        ELSE 'missing'
    END AS status
FROM videos v
LEFT JOIN job_state j ON j.id = (
    SELECT max(id) FROM jobs WHERE kind = 'download' AND video_id = v.id
);

-- Why a subscription's download policy skips an inventory entry, or NULL when it selects it. The
-- first reason that applies wins. Whether the library already has the video is not part of the
-- rule: apply_policy only queues entries it has never seen. The statuses under not_ready are
-- NOT_READY in app/youtube.py.
CREATE VIEW entry_selection AS
SELECT
    e.*,
    CASE
        WHEN s.download_policy = 'none' THEN 'policy_none'
        WHEN s.enabled = 0 THEN 'subscription_off'
        WHEN e.removed_at IS NOT NULL THEN 'removed'
        WHEN coalesce(e.live_status, '') IN ('is_upcoming', 'is_live', 'post_live')
            THEN 'not_ready'
        WHEN s.kind = 'channel'
            AND e.video_type NOT IN (SELECT value FROM json_each(s.content_types)) THEN 'tab_off'
        WHEN s.download_policy = 'all' OR e.baseline = 0
            OR (s.download_policy = 'recent' AND e.position < s.recent_count) THEN NULL
        ELSE 'before_subscribing'
    END AS skip_reason
FROM source_entries e
JOIN subscriptions s ON s.id = e.subscription_id;
