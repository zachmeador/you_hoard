/** @import { SystemInfo } from './types' */
import { api } from './api.js'
import { whenShort } from './format.js'
import { HOLD_TITLES } from './jobs.js'

const LOW_DISK = 0.1

class SystemState {
  /** @type {SystemInfo | null} */
  info = $state(null)

  /** What needs the owner's attention, shown as the dot on System in the nav. */
  problems = $derived.by(() => {
    const info = this.info
    /** @type {string[]} */
    const list = []
    if (!info) return list
    if (info.disk && info.disk.free / info.disk.total < LOW_DISK) list.push('Disk almost full')
    if (!info.ffmpeg) list.push('ffmpeg is missing')
    if (!info.js_runtime) list.push('No JavaScript runtime for yt-dlp')
    if (info.cookies === 'unreadable') list.push("The cookies file can't be read")
    const cause = info.youtube_hold_cause
    if (cause && cause !== 'asked') list.push(`${HOLD_TITLES[cause]}; downloads and checks are waiting`)
    if (info.extras_held_until) {
      list.push(`YouTube is refusing subtitles; they wait until ${whenShort(info.extras_held_until)}`)
    }
    return list
  })

  async refresh() {
    this.info = await api.system.get()
  }
}

export const system = new SystemState()
