"""Every number that sets how fast YouHoard talks to YouTube.

Three more live elsewhere: `download_interval_minutes`, the setting that spaces out downloads,
`max_concurrent_downloads`, a setting that caps parallel downloads, and `YTDLP_REQUEST_INTERVAL`,
the config value that spaces out when adapter calls begin.
"""

# Seconds yt-dlp sleeps between requests while extracting a video, and between the pages of a
# channel or playlist listing.
REQUEST_SLEEP = 0.75
LISTING_SLEEP = 1
# Seconds yt-dlp sleeps between subtitle files; YouTube rate-limits subtitles first.
SUBTITLE_SLEEP = 5

# Seconds, as a range to draw from, that no other job of the kind starts after one starts or
# finishes. The gate enforces it across all workers and keeps it through a restart.
REST = {"check": (20.0, 40.0)}
# Downloads rest for the `download_interval_minutes` setting instead, drawn from this share of it
# on either side so they don't keep a beat. Its default, an hour, is about 24 downloads a day, and
# it is set for a queue of a thousand videos: a connection without cookies that downloads a few
# dozen in a day gets bot-checked, and can stay blocked for days.
DOWNLOAD_REST_SPREAD = (0.75, 1.25)
# Kinds that share another's rest. Extras jobs, which fetch the subtitles and live chat a download
# missed, are small but ask for what YouTube refuses first, so neither they nor a download start
# within a download's rest of either.
REST_WITH = {"extras": "download"}

# How long YouTube work is on hold after a bot check, longer each time YouTube refuses in a row.
BLOCK_HOLDS = (3600, 2 * 3600, 4 * 3600, 8 * 3600, 12 * 3600)
# How long subtitles and live chat alone are on hold after YouTube refuses one, longer each time it
# refuses again in a row. YouTube limits these on its own, far more tightly than video, and its
# limit outlasts an hour, so asking again soon only starts another hold. The video came through,
# so this stays apart from the ladder above. Extras jobs fetch what was lost once it ends.
EXTRAS_HOLDS = (24 * 3600, 2 * 24 * 3600, 4 * 24 * 3600, 7 * 24 * 3600)
# Calls of one kind (downloads, checks or lookups) that fail for no particular reason, this many in
# a row and each about a different video, subscription or URL, look like a refusal in words
# YouHoard doesn't know, or trouble with the connection. YouTube work is then on hold for the first
# of these; each further one, before a call of that kind goes through, holds it for the next. This
# ladder is apart from the refusals' one.
FAILURE_STREAK = 3
FAILURE_HOLDS = (3600, 2 * 3600, 4 * 3600, 8 * 3600, 12 * 3600)

# Seconds a job waits before its next try after failing for no particular reason.
RETRY_DELAYS = (15 * 60, 60 * 60, 4 * 60 * 60)

# Seconds a download waits to try again after a premiere is due to start, and, when YouTube doesn't
# say when it starts, after each try.
PREMIERE_DELAY = 10 * 60
PREMIERE_RECHECK = 60 * 60

# How many times the adapter repeats a lookup or listing that failed for no particular reason, and
# the seconds before the first repeat; each later one waits three times as long. Downloads aren't
# repeated here: the job retries them on RETRY_DELAYS.
CALL_RETRIES = 2
CALL_RETRY_SLEEP = 5
