import { FormField } from '@/components/ui/FormField'
import { Input } from '@/components/ui/Input'
import { cn } from '@/lib/utils'
import {
  FILE_ACTIONS, FILE_ACTION_WORDS, fileMatchLabel, fileMatchPayload, fileMatchProblem,
  type FileAction, type FileMatchDraft,
} from './serverAlertRule'

const ACTION_LABELS: Record<FileAction, string> = {
  created: 'Added', modified: 'Changed', renamed: 'Renamed', deleted: 'Deleted', permissions_changed: 'Permissions',
}

/** The editor of a file change rule (host_file_change): kinds of change, folder, extensions, names, trusted publishers. */
export function FileChangeFields({ value, onChange }: {
  value: FileMatchDraft
  onChange: (next: FileMatchDraft) => void
}) {
  const set = (patch: Partial<FileMatchDraft>) => onChange({ ...value, ...patch })
  const toggle = (a: FileAction) =>
    set({ actions: value.actions.includes(a) ? value.actions.filter((x) => x !== a) : FILE_ACTIONS.filter((x) => x === a || value.actions.includes(x)) })
  const problem = fileMatchProblem(value)
  const match = fileMatchPayload(value)
  return (
    <div className="space-y-3">
      <FormField label="Changes" required hint="Each kind of change is its own alert per server.">
        <div className="flex flex-wrap gap-1.5" role="group" aria-label="Kinds of change">
          {FILE_ACTIONS.map((a) => (
            <button key={a} type="button" onClick={() => toggle(a)} aria-pressed={value.actions.includes(a)}
              title={`Files ${FILE_ACTION_WORDS[a]}`}
              className={cn('rounded-md border px-2.5 py-1 text-xs transition-colors',
                value.actions.includes(a) ? 'border-primary bg-primary/10 text-primary' : 'border-border text-muted hover:text-text')}>
              {ACTION_LABELS[a]}
            </button>
          ))}
        </div>
      </FormField>
      <div className="grid gap-2 sm:grid-cols-2">
        <FormField label="Under folder (optional)" hint="Only changes in this folder and below. The server's file integrity policy must watch it.">
          <Input value={value.folder} onChange={(e) => set({ folder: e.target.value })} placeholder="C:\inetpub"
            aria-label="Folder" />
        </FormField>
        <FormField label="Extensions (optional)" hint="Comma separated, without the dot (aspx, exe, dll).">
          <Input value={value.extensions} onChange={(e) => set({ extensions: e.target.value })} placeholder="aspx, ashx, exe"
            aria-label="Extensions" />
        </FormField>
        <FormField label="File names (optional)" hint="Exact names, comma separated, case-insensitive.">
          <Input value={value.names} onChange={(e) => set({ names: e.target.value })} placeholder="web.config"
            aria-label="File names" />
        </FormField>
        <FormField label="Trusted publishers (optional)"
          hint="A program with a valid signature from one of these publishers never matches (comma separated, exact signer name).">
          <Input value={value.trusted_publishers} onChange={(e) => set({ trusted_publishers: e.target.value })}
            placeholder="Microsoft Corporation" aria-label="Trusted publishers" />
        </FormField>
      </div>
      {problem ? (
        <p className="text-xs text-warning" role="status">{problem}</p>
      ) : (
        <p className="text-xs text-muted">
          Fires on <span className="text-text">{fileMatchLabel(match)}</span> reported by a server's file integrity record.
          One alert per server and kind of change; a repeat updates it and pages again only after the cooldown. The alert
          closes by itself after the event expiry window without a new change. A server in a maintenance window records
          the changes without alerting. The rule matches what the agent reports: it does not make the agent watch more
          folders (Agent policies › File integrity).
        </p>
      )}
    </div>
  )
}
