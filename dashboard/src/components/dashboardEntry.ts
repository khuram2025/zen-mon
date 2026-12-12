// Compare the code loaded by this tab with the entry point served by Nginx.
// An API version alone can change while the old page and menu are still running.
export function dashboardEntry(html: string): string | null {
  for (const [tag] of html.matchAll(/<script\b[^>]*>/gi)) {
    if (!/\stype=["']module["']/i.test(tag)) continue
    const src = tag.match(/\ssrc=["'](\/assets\/index-[\w-]+\.js)["']/i)
    if (src) return src[1]
  }
  return null
}

export async function latestDashboardEntry(signal: AbortSignal): Promise<string> {
  const page = await fetch('/index.html', { cache: 'no-store', mode: 'same-origin', redirect: 'error', signal })
  const entry = page.ok && page.headers.get('content-type')?.includes('text/html')
    ? dashboardEntry(await page.text())
    : null
  // Keep the last known result during an outage or an incomplete deployment.
  if (!entry) throw new Error('Dashboard entry unavailable')
  return entry
}
