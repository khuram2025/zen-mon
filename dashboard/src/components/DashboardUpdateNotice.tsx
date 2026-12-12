import { useQuery } from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'
import { dashboardEntry, latestDashboardEntry } from './dashboardEntry'

const loaded = typeof document === 'undefined' ? null : dashboardEntry(document.head.innerHTML)

export function DashboardUpdateNotice() {
  const { data: served } = useQuery({
    queryKey: ['dashboard-entry'],
    queryFn: ({ signal }) => latestDashboardEntry(signal),
    enabled: Boolean(loaded),
    retry: false,
    refetchInterval: 60_000,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: 'always',
    refetchOnReconnect: 'always',
  })
  if (!loaded || !served || loaded === served) return null
  // A forced refresh can discard a partially completed policy or other edits.
  return (
    <div role="status" className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-primary/30 bg-primary/10 px-4 py-2 text-sm text-text">
      <span>Dashboard updated. Save your work, then reload to see the latest pages and controls.</span>
      <button type="button" onClick={() => window.location.reload()}
        className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 font-medium text-white hover:bg-primary/90">
        <RefreshCw aria-hidden="true" className="h-4 w-4" /> Reload dashboard
      </button>
    </div>
  )
}
