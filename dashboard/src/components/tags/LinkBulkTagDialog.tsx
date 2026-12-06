import { useEffect, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Tags } from 'lucide-react'
import { api } from '@/lib/api'
import { apiErrorMessage } from '@/lib/utils'
import { Button } from '@/components/ui/Button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/Dialog'
import { FormField } from '@/components/ui/FormField'
import { toast } from '@/components/ui/Toast'
import { TagPicker } from './TagPicker'

type LinkKey = { device_id: string; if_index: number }

export function LinkBulkTagDialog({
  open, onOpenChange, links, onDone,
}: {
  open: boolean
  onOpenChange: (o: boolean) => void
  links: LinkKey[]
  onDone: () => void
}) {
  const qc = useQueryClient()
  const [add, setAdd] = useState<string[]>([])
  const [remove, setRemove] = useState<string[]>([])
  useEffect(() => {
    if (!open) { setAdd([]); setRemove([]) }
  }, [open])

  const run = useMutation({
    mutationFn: async () =>
      (await api.post('/link-utilization/bulk-tag', { links, add, remove }))
        .data as { updated: number },
    onSuccess: (res) => {
      toast.success(`Tags updated on ${res.updated} link${res.updated === 1 ? '' : 's'}`)
      qc.invalidateQueries({ queryKey: ['link-utilization'] })
      qc.invalidateQueries({ queryKey: ['tags'] })
      for (const id of new Set(links.map(link => link.device_id))) {
        qc.invalidateQueries({ queryKey: ['device', id, 'interfaces'] })
      }
      onOpenChange(false)
      onDone()
    },
    onError: (e: any) => toast.error('Bulk tag failed', apiErrorMessage(e)),
  })

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Tags className="h-5 w-5 text-primary" />
            Tag {links.length} link{links.length === 1 ? '' : 's'}
          </DialogTitle>
          <DialogDescription>
            Choose existing tags or type a name to create one.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <FormField label="Add tags">
            <TagPicker module="network" value={add} onChange={setAdd} placeholder="Tags to add…" />
          </FormField>
          <FormField label="Remove tags">
            <TagPicker module="network" value={remove} onChange={setRemove} placeholder="Tags to remove…" allowCreate={false} />
          </FormField>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={run.isPending}>
            Cancel
          </Button>
          <Button
            onClick={() => run.mutate()}
            disabled={run.isPending || (add.length === 0 && remove.length === 0)}
          >
            {run.isPending ? 'Applying…' : `Apply to ${links.length}`}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
