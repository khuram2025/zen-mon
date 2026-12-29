import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { apiErrorMessage } from '@/lib/utils'
import { Button } from '@/components/ui/Button'

type Inventory = {
  version: string; devices: number; agents: number; sites: number; sensors: number
  database_bytes: number; history_bytes: number; tables: number; views: number; queued: number
}
type Report = { source: Inventory; blockers: string[] }
type Plan = { plan_id: string; source: Inventory; hostname: string; inventory: { cluster: string; profile: string } }
const initial = { cluster: '', hostname: '', controller_a: '', controller_b: '', voter: '', third_data: true }
const stages = ['Source checks', 'Destination', 'Review', 'Staging']
const bytes = (n: number) => (n / 2 ** 30).toLocaleString(undefined, { maximumFractionDigits: 2 }) + ' GiB'

export function MigrationWizard() {
  const [step, setStep] = useState(0)
  const [fields, setFields] = useState(initial)
  const query = useQuery<Report>({
    queryKey: ['ha-migration-source'], queryFn: async () => (await api.get('/ha/migration/inventory')).data,
    retry: false, refetchOnWindowFocus: false, gcTime: 0,
  })
  const plan = useMutation({
    mutationFn: async () => (await api.post<Plan>('/ha/migration/plan', fields)).data,
    onSuccess: () => setStep(3),
  })
  const source = query.data?.source
  const addressFields = [
    ['controller_a', 'Controller A'], ['controller_b', 'Controller B'],
    ['voter', fields.third_data ? 'Third data voter' : 'Voting witness'],
  ] as const
  const addresses = addressFields.map(([key]) => fields[key].trim())
  const valid = new Set(addresses).size === 3 && addresses.every(value =>
    value.split('.').length === 4 && value.split('.').every(v => /^(0|[1-9]\d{0,2})$/.test(v) && Number(v) <= 255))
    && /^[a-z][a-z0-9-]{0,38}$/.test(fields.cluster) && /^[a-z0-9.-]+\.[a-z]+$/i.test(fields.hostname)
  function download() {
    if (!plan.data) return
    const url = URL.createObjectURL(new Blob([JSON.stringify(plan.data, null, 2)], { type: 'application/json' }))
    const link = document.createElement('a')
    link.href = url
    link.download = 'zenplus-ha-' + plan.data.plan_id + '.json'
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
  return <section className="max-w-4xl space-y-5 rounded-xl border border-border bg-surface p-5">
    <header>
      <p className="text-xs font-medium uppercase tracking-wide text-muted">Standalone controller</p>
      <h2 className="mt-1 text-lg font-semibold">Prepare high availability</h2>
      <p className="mt-1 text-sm text-muted">Plan a migration to fresh hosts. Your current controller stays online. No settings, addresses or data will be switched here.</p>
    </header>
    <ol className="grid grid-cols-2 gap-2 text-sm sm:grid-cols-4">
      {stages.map((label, index) => <li key={label} aria-current={step === index ? 'step' : undefined}
        className={'rounded-md border px-3 py-2 ' + (step === index ? 'border-primary font-semibold' : 'border-border text-muted')}>
        {index + 1}. {label}</li>)}
    </ol>
    {step === 0 && <>
      {query.isFetching && <p role="status">Checking databases and collector queues…</p>}
      {query.isError && <p role="alert">Inventory unavailable. {apiErrorMessage(query.error)}</p>}
      {source && <>
        <div className="grid gap-3 sm:grid-cols-3">
          {[['PostgreSQL', bytes(source.database_bytes)], ['ClickHouse', bytes(source.history_bytes)],
            ['Collector backlog', source.queued.toLocaleString() + ' bytes']].map(([title, value]) =>
            <div key={title} className="rounded-md bg-surface2 p-3"><p className="text-xs text-muted">{title}</p><strong>{value}</strong></div>)}
        </div>
        <p className="text-sm">v{source.version} · {source.sites} sites · {source.devices} devices · {source.agents} agents · {source.sensors} sensors · {source.tables} analytics tables · {source.views} views</p>
        {query.data?.blockers.map(item => <p role="alert" key={item}>{item}</p>)}
        <p className="text-sm text-muted">Sizes reflect current usage. Allow extra space for backups, indexes, merges and growth on each data host.</p>
      </>}
      <Button variant="outline" onClick={() => void query.refetch()} disabled={query.isFetching}>Check again</Button>
    </>}
    {step === 1 && <>
      <fieldset className="space-y-2 text-sm">
        <legend className="mb-2 font-semibold">Data protection</legend>
        {([true, false] as const).map(value => <label key={String(value)} className="flex items-start gap-2">
          <input type="radio" name="data-policy" checked={fields.third_data === value}
            onChange={() => setFields({ ...fields, third_data: value })} />
          {value ? 'Three data hosts. Two copies can remain available during a single failure.' :
            'Two controllers and a witness. Analytics writes wait for recovery. Unbuffered senders may lose data.'}
        </label>)}
      </fieldset>
      <div className="grid gap-3 sm:grid-cols-2">
        {([['cluster', 'Cluster name', 'branch-pair'], ['hostname', 'Shared DNS name', 'monitor.example.org'],
          ...addressFields.map(([k, title], i) => [k, title + ' IPv4', '192.0.2.' + (i + 1)] as const)] as const)
          .map(([key, title, hint]) => <label key={key} className="space-y-1 text-sm">{title}
            <input className="block w-full rounded-md border border-border bg-surface2 px-3 py-2" autoComplete="off"
              value={String(fields[key])} placeholder={hint} onChange={e => setFields({ ...fields, [key]: e.target.value.trim() })} />
          </label>)}
      </div>
      <p className="text-sm text-muted">Use three distinct addresses in independent failure domains. Use lowercase letters, digits and hyphens for the cluster name. Routing and certificates are verified separately on the hosts.</p>
    </>}
    {step === 2 && <>
      <h3 className="font-semibold">{fields.cluster} · {fields.hostname}</h3>
      {addressFields.map(([key, label]) => <div className="flex justify-between text-sm" key={key}>
        <span>{label}</span><code>{fields[key]}</code></div>)}
      <p className="text-sm">Creating a plan checks the source again and records the request in the audit log. Store the plan privately. It contains internal host addresses and no credentials.</p>
      {plan.isError && <p role="alert">{apiErrorMessage(plan.error)}</p>}
    </>}
    {step === 3 && plan.data && <>
      <h3 className="font-semibold">Plan prepared · Cutover locked</h3>
      <p className="break-all text-xs text-muted">{plan.data.plan_id}</p>
      <ol className="list-decimal space-y-2 pl-5 text-sm">
        <li>Verify a restore from backup. Prepare isolated, empty hosts with matching versions and independent certificates.</li>
        <li>Rehearse the copy on the staging hosts. Compare the database manifests and verify that both controllers see the same history.</li>
        <li>Verify fencing, routing, sender queues and failover in both directions before scheduling a cutover. Keep customer reboots manual.</li>
      </ol>
      <p className="text-sm text-muted">This build supports offline staging only. No migration has run on this controller.</p>
      <Button onClick={download}>Download staging plan</Button>
    </>}
    <footer className="flex items-center justify-between border-t border-border pt-4">
      {step > 0 ? <Button variant="outline" disabled={plan.isPending} onClick={() => {
        plan.reset()
        setStep(step === 3 ? 0 : step - 1)
        if (step === 3) void query.refetch()
      }}>{step === 3 ? 'Return to checks' : 'Back'}</Button> : <span />}
      {step < 3 && <Button disabled={plan.isPending || (step === 0 && (!source || query.isFetching || query.isError || !!query.data?.blockers.length)) ||
        (step === 1 && !valid)} onClick={() => step === 2 ? plan.mutate() : setStep(step + 1)}>
        {step === 2 ? plan.isPending ? 'Checking…' : 'Create plan' : 'Continue'}</Button>}
    </footer>
  </section>
}
