/**
 * Settings -> System status: restart (reboot) the appliance.
 *
 * Ubuntu's own updates (kernel, C library) take effect only after a restart; the card says when one is waiting,
 * in product words (a count, never package names or versions). The restart goes through
 * POST /system/restart (server/app/api/v1/appliance_restart.py), which records a planned monitoring interruption
 * and asks the root helper to restart about 5 seconds later.
 */
import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2, Power } from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage } from '@/lib/utils'
import { Button } from '@/components/ui/Button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/Dialog'
import { toast } from '@/components/ui/Toast'

export interface RestartStatus {
  required: boolean
  pending_updates: number
  scheduled: boolean
  uptime_s: number | null
}

export const RESTART_KEY = ['system', 'restart'] as const

export function uptimeText(seconds: number | null | undefined): string {
  if (seconds == null) return 'unavailable'
  const days = Math.floor(seconds / 86_400)
  const hours = Math.floor((seconds % 86_400) / 3_600)
  const minutes = Math.floor((seconds % 3_600) / 60)
  if (days) return `${days} day${days === 1 ? '' : 's'} ${hours} h`
  if (hours) return `${hours} h ${minutes} min`
  return `${minutes} min`
}

export function RestartCard() {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const { data } = useQuery<RestartStatus>({
    queryKey: RESTART_KEY,
    queryFn: async () => (await api.get('/system/restart')).data,
    refetchInterval: 60_000,
  })
  const restart = useMutation({
    mutationFn: async () => (await api.post('/system/restart', { confirm: true })).data,
    onSuccess: () => {
      setOpen(false)
      toast.success('Appliance restarting', 'The dashboard reconnects in about 2–3 minutes. Monitoring resumes on its own.')
      queryClient.invalidateQueries({ queryKey: RESTART_KEY })
    },
    onError: (e: unknown) => {
      setOpen(false)
      toast.error('Restart not started', apiErrorMessage(e))
    },
  })

  const required = !!data?.required
  const pending = data?.pending_updates || 0
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2"><Power className="h-4 w-4 text-primary" /> Restart</CardTitle>
        <p className="text-xs text-muted">Restart the appliance, for example to finish operating system updates.</p>
      </CardHeader>
      <CardContent className="space-y-3">
        {data?.scheduled ? (
          <p role="status" className="text-sm text-warning-fg">The appliance is restarting.</p>
        ) : required ? (
          <p role="status" className="text-sm text-warning-fg">
            Restart required: {pending > 0 ? `${pending} operating system update${pending === 1 ? '' : 's'}` : 'operating system updates'} take
            effect after a restart.
          </p>
        ) : (
          <p className="text-sm">No restart required.</p>
        )}
        <p className="text-xs text-muted">Running for {uptimeText(data?.uptime_s)}.</p>
        <Button size="sm" variant={required ? 'default' : 'outline'} onClick={() => setOpen(true)}
                disabled={!data || data.scheduled || restart.isPending}>
          <Power /> Restart appliance…
        </Button>
      </CardContent>
      <Dialog open={open} onOpenChange={(next) => !restart.isPending && setOpen(next)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Restart the appliance?</DialogTitle>
            <DialogDescription>
              The appliance restarts about 5 seconds after you confirm. Monitoring, alerting and this dashboard are
              unavailable for about 2–3 minutes; the gap is recorded as a planned restart, not as outages. It is
              refused while an update or a backup is running.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setOpen(false)} disabled={restart.isPending}>Cancel</Button>
            <Button variant="destructive" onClick={() => restart.mutate()} disabled={restart.isPending}>
              {restart.isPending ? <Loader2 className="animate-spin" /> : <Power />} Restart now
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  )
}
