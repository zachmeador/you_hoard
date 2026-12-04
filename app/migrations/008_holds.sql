-- "Paused" named two things: a job the owner paused, and the gate stopping all YouTube work. The
-- gate's stop is now a hold, and a refused subtitle starts a hold of its own on subtitles alone.

-- The views are rebuilt from app/views.sql once the migrations have run.
DROP VIEW IF EXISTS video_status;
DROP VIEW IF EXISTS job_state;

ALTER TABLE youtube_pause RENAME TO youtube_hold;
ALTER TABLE youtube_hold RENAME COLUMN paused_until TO held_until;
-- When subtitles and live chat may be asked for again; NULL when they aren't on hold.
ALTER TABLE youtube_hold ADD COLUMN extras_held_until TEXT;
-- Refusals of a subtitle or live chat in a row; a fetch that saves one without a refusal resets it.
ALTER TABLE youtube_hold ADD COLUMN extras_refusals INTEGER NOT NULL DEFAULT 0;
-- What YouTube said when it refused the subtitle or chat that started the hold.
ALTER TABLE youtube_hold ADD COLUMN extras_reason TEXT;

-- A hold that came from a refused subtitle stopped all of YouTube. Running when this lands, it
-- becomes a hold on subtitles for the first day; one that has ended is just cleared.
UPDATE youtube_hold SET
    extras_held_until = CASE WHEN held_until > strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
        THEN strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+1 day') END,
    extras_refusals = CASE WHEN held_until > strftime('%Y-%m-%dT%H:%M:%SZ', 'now') THEN 1 ELSE 0 END,
    extras_reason = CASE WHEN held_until > strftime('%Y-%m-%dT%H:%M:%SZ', 'now') THEN reason END,
    held_until = NULL,
    cause = NULL,
    reason = NULL
WHERE cause = 'extras';

-- A paused job keeps the reason it was queued for; why it is paused has a column of its own.
ALTER TABLE jobs ADD COLUMN pause_reason TEXT;
UPDATE jobs SET pause_reason = reason, reason = resume_reason WHERE status = 'paused';
ALTER TABLE jobs DROP COLUMN resume_reason;

-- A refused extras job no longer waits a day of its own: it waits on the shared hold.
UPDATE jobs SET run_after = NULL WHERE status = 'queued' AND kind = 'extras' AND reason = 'refused';

UPDATE events SET event = 'youtube.held' WHERE event = 'youtube.paused';
UPDATE events SET event = 'youtube.released' WHERE event = 'youtube.resumed';
