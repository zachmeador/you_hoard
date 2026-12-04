/** @import { Job, JobCounts, HoldCause } from './types' */
import { api } from './api.js'

/** @returns {JobCounts} */
const emptyCounts = () => ({
  queued: 0,
  waiting: 0,
  paused: 0,
  running: 0,
  failed: 0,
  completed: 0,
  cancelled: 0
})

class QueueState {
  counts = $state(emptyCounts())
  /** @type {Job[]} */
  running = $state([])
  /** When YouTube work may continue, while it's on hold. @type {string | null} */
  youtubeHeldUntil = $state(null)
  /** What started the hold. @type {HoldCause | null} */
  youtubeHoldCause = $state(null)
  /** The words behind the hold: what YouTube said, or why downloads stopped. @type {string | null} */
  youtubeHoldReason = $state(null)
  /** When subtitles and live chat may be asked for again, while they're on hold. @type {string | null} */
  extrasHeldUntil = $state(null)
  /** What YouTube said when it refused them. @type {string | null} */
  extrasHoldReason = $state(null)
  /** How many times in a row YouTube has refused them. */
  extrasRefusals = $state(0)
  /** When the next download may start, while downloads rest between one another. @type {string | null} */
  downloadRestUntil = $state(null)

  /** Running downloads by video id, for their progress. */
  byVideo = $derived.by(() => {
    /** @type {Map<number, Job>} */
    const map = new Map()
    for (const job of this.running) if (job.kind === 'download' && job.video) map.set(job.video.id, job)
    return map
  })

  /** Changes when a job starts, finishes or changes state, so pages know to reload. */
  signature = $derived(
    `${this.running.map((j) => j.id).join(',')}|${this.counts.queued}|${this.counts.waiting}|${this.counts.paused}|${this.counts.failed}`
  )

  /** @param {number} videoId */
  jobFor(videoId) {
    return this.byVideo.get(videoId)
  }

  async refresh() {
    const res = await api.jobs.list({ status: 'running', limit: 50 })
    this.counts = { ...emptyCounts(), ...res.counts }
    this.youtubeHeldUntil = res.youtube_held_until ?? null
    this.youtubeHoldCause = res.youtube_hold_cause ?? null
    this.youtubeHoldReason = res.youtube_hold_reason ?? null
    this.extrasHeldUntil = res.extras_held_until ?? null
    this.extrasHoldReason = res.extras_hold_reason ?? null
    this.extrasRefusals = res.extras_refusals ?? 0
    this.downloadRestUntil = res.download_rest_until ?? null
    this.running = res.items
  }
}

export const queue = new QueueState()
