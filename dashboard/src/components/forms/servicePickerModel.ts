/**
 * A "Service stopped" rule (host_service_down) names one service or several in its `target`, comma separated
 * (host_depth_metrics.service_targets on the server). Several services give one incident per server and service.
 */

/** alert_rules.target is VARCHAR(255) (host_alert_rules._TARGET_MAX). */
export const MAX_SERVICE_TARGET = 255

/** The names in a target: trimmed, no blanks, no repeats ignoring case (the first spelling is kept). */
export function splitServiceTargets(target: string | null | undefined): string[] {
  const out: string[] = []
  const seen = new Set<string>()
  for (const part of String(target ?? '').split(/[,\n]+/)) {
    const name = part.trim()
    if (name && !seen.has(name.toLowerCase())) {
      seen.add(name.toLowerCase())
      out.push(name)
    }
  }
  return out
}

/** The target as stored: "a, b". */
export function joinServiceTargets(names: readonly string[]): string {
  return splitServiceTargets(names.join(',')).join(', ')
}

/** "Service nginx stopped", "Any of 3 services stopped (MSSQLSERVER, SQLSERVERAGENT, SQLBrowser)". */
export function serviceRuleLabel(target: string | null | undefined): string {
  const names = splitServiceTargets(target)
  if (names.length === 0) return 'Service ? stopped'
  if (names.length === 1) return `Service ${names[0]} stopped`
  const shown = names.length > 4 ? `${names.slice(0, 4).join(', ')} and ${names.length - 4} more` : names.join(', ')
  return `Any of ${names.length} services stopped (${shown})`
}

/** Whether a rule's target names this service (ignoring case). */
export function targetNamesService(target: string | null | undefined, service: string): boolean {
  const key = service.trim().toLowerCase()
  return splitServiceTargets(target).some((n) => n.toLowerCase() === key)
}
