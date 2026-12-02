/**
 * Service states the agents report. Windows uses the service control
 * manager's words (running, stopped, start_pending, …). Linux agents map
 * systemd onto them and add two of their own for enabled units that are
 * inactive by design, which are never "an automatic service that stopped":
 *
 * - `exited`: a oneshot job that ended successfully, or has not been asked
 *   to run this boot (grub-common, e2scrub_reap, cloud-init-local).
 * - `skipped`: systemd did not start the unit because its start conditions
 *   were not met (thermald on a virtual machine).
 *
 * A "Service stopped" rule that names such a unit still fires on it.
 */
const IDLE_STATES = new Set(['exited', 'skipped'])

export function isIdleServiceState(state: string | null | undefined): boolean {
  return IDLE_STATES.has((state || '').trim().toLowerCase())
}

const LABELS: Record<string, string> = {
  not_found: 'Not installed',
  exited: 'Not running (one-time job)',
  skipped: 'Skipped (condition not met)',
}

const HINTS: Record<string, string> = {
  exited: 'A one-time job that is not meant to keep running: it finished, or nothing asked it to run since boot.',
  skipped: 'systemd did not start it because its start conditions are not met on this server.',
}

/** "Not running (one-time job)", "Stop pending", … for a reported state. */
export function serviceStateLabel(state: string | null | undefined): string {
  const s = (state || '').trim()
  if (!s) return 'Unknown'
  const known = LABELS[s.toLowerCase()]
  if (known) return known
  return s.charAt(0).toUpperCase() + s.slice(1).replace(/_/g, ' ')
}

/** A tooltip for the states whose label needs explaining, else undefined. */
export function serviceStateHint(state: string | null | undefined): string | undefined {
  return HINTS[(state || '').trim().toLowerCase()]
}
