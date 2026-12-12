import { FormField } from '@/components/ui/FormField'
import { Input } from '@/components/ui/Input'
import { execMatchLabel, execMatchPayload, execMatchProblem, type ExecMatchDraft } from './serverAlertRule'

/** The editor of a process execution rule (host_process_exec): programs, parents, path fragments, publishers. */
export function ProcessExecFields({ value, onChange }: {
  value: ExecMatchDraft
  onChange: (next: ExecMatchDraft) => void
}) {
  const set = (patch: Partial<ExecMatchDraft>) => onChange({ ...value, ...patch })
  const problem = execMatchProblem(value)
  const match = execMatchPayload(value)
  return (
    <div className="space-y-3">
      <p className="text-xs text-muted">
        Name at least one program, parent program or path fragment. Every condition you fill in must hold; a list
        matches when any of its entries does. Comparisons ignore case. The command line is never matched or sent.
        The rule needs the process execution record turned on in the server's agent policy (Agent policies › Process
        execution record). It matches what the agent records and never makes it collect more.
      </p>
      <div className="grid gap-2 sm:grid-cols-2">
        <FormField label="Program (optional)" hint="Exact file names, comma separated (cmd.exe, powershell.exe).">
          <Input value={value.image_names} onChange={(e) => set({ image_names: e.target.value })}
            placeholder="cmd.exe, powershell.exe" aria-label="Programs" />
        </FormField>
        <FormField label="Started by (optional)" hint="Exact file names of the parent program, comma separated (w3wp.exe).">
          <Input value={value.parent_names} onChange={(e) => set({ parent_names: e.target.value })}
            placeholder="w3wp.exe" aria-label="Parent programs" />
        </FormField>
        <FormField label="Path contains (optional)"
          hint="Plain text found in the program's full path, comma separated, no wildcards (\temp\, \inetpub\).">
          <Input value={value.path_contains} onChange={(e) => set({ path_contains: e.target.value })}
            placeholder="\temp\, \inetpub\" aria-label="Path fragments" />
        </FormField>
        <FormField label="Trusted publishers (optional)"
          hint="A program with a valid embedded signature from one of these publishers never matches (comma separated, exact signer name).">
          <Input value={value.trusted_publishers} onChange={(e) => set({ trusted_publishers: e.target.value })}
            placeholder="Microsoft Corporation" aria-label="Trusted publishers" />
        </FormField>
      </div>
      <label className="flex cursor-pointer items-start gap-2 rounded-md border border-border px-3 py-2">
        <input type="checkbox" className="mt-0.5 h-3.5 w-3.5 accent-primary" checked={value.unsigned_only}
          onChange={(e) => set({ unsigned_only: e.target.checked })} aria-label="Unsigned programs only" />
        <span className="text-xs">
          <span className="font-medium">Unsigned programs only</span><br />
          <span className="text-muted">Leaves out programs with a valid embedded or catalog signature. A program whose signature was not checked counts as unsigned.</span>
        </span>
      </label>
      {problem ? (
        <p className="text-xs text-warning" role="status">{problem}</p>
      ) : (
        <p className="text-xs text-muted">
          Fires on <span className="text-text">{execMatchLabel(match)}</span> in a server's process execution record.
          One alert per server and program; a repeat updates it and pages again only after the cooldown. The alert
          closes by itself after the event expiry window without a new start. A server in a maintenance window records
          the starts without alerting.
        </p>
      )}
    </div>
  )
}
