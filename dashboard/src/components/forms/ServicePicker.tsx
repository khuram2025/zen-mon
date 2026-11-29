import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { Check, ChevronDown, Loader2, Plus, Search, X } from 'lucide-react'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/Popover'
import { api } from '@/lib/api'
import { cn } from '@/lib/utils'
import { joinServiceTargets, splitServiceTargets, MAX_SERVICE_TARGET } from './servicePickerModel'

/** One service name the servers report (GET /host-alert-rules/service-names). */
export interface ServiceNameOption {
  name: string
  display_name: string | null
  category: string
  category_label: string
  servers: number
  stopped: number
  platforms: string[]
}

interface ServiceNamesResponse {
  items: ServiceNameOption[]
  total: number
}

const PLATFORM_WORD: Record<string, string> = { windows: 'Windows', linux: 'Linux' }

function platformText(platforms: string[]): string {
  const words = Array.from(new Set(platforms.map((p) => PLATFORM_WORD[p] ?? 'Other')))
  return words.join(' + ')
}

/**
 * The services a "Service stopped" rule watches, picked from what the servers report (Windows services and
 * systemd units), searchable, with several at once unless `multiple` is false. A name no server reports yet
 * can still be typed and added. The value is the rule's `target`: the names, comma separated.
 *
 * `serverId` narrows the list to one server's services (a rule scoped to one server, the server's own page).
 */
export function ServicePicker({
  value, onChange, serverId, multiple = true, id, ariaLabel = 'Services', invalid,
}: {
  value: string
  onChange: (value: string) => void
  serverId?: string | null
  multiple?: boolean
  id?: string
  ariaLabel?: string
  invalid?: boolean
}) {
  const selected = useMemo(() => splitServiceTargets(value), [value])
  const chosen = useMemo(() => new Set(selected.map((n) => n.toLowerCase())), [selected])
  const [open, setOpen] = useState(false)
  const [text, setText] = useState('')
  const [q, setQ] = useState('')
  const [active, setActive] = useState(0)
  const listId = useId()
  const inputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    const t = window.setTimeout(() => setQ(text.trim()), 200)
    return () => window.clearTimeout(t)
  }, [text])

  const server = serverId && serverId !== '__pick__' ? serverId : null
  const names = useQuery({
    queryKey: ['host-alert-rules', 'service-names', server ?? '', q],
    queryFn: async () => (await api.get<ServiceNamesResponse>('/host-alert-rules/service-names', {
      params: { q: q || undefined, server_id: server ?? undefined, limit: 50 },
    })).data,
    enabled: open,
    staleTime: 60_000,
    placeholderData: keepPreviousData,
  })

  const items = names.data?.items ?? []
  const typed = text.trim()
  // A typed name nobody reports yet (a service about to be installed) can still be watched.
  const offerTyped = typed.length > 0 && !/[,\n]/.test(typed) && !chosen.has(typed.toLowerCase())
    && !items.some((i) => i.name.toLowerCase() === typed.toLowerCase())
  // Matches first (Enter picks the best one), the typed name last.
  const rows = [...items.map((i) => ({ typed: false as const, ...i })), ...(offerTyped ? [{ typed: true as const, name: typed }] : [])]
  useEffect(() => { setActive(0) }, [q, open])

  const joined = joinServiceTargets(selected)
  const tooLong = joined.length > MAX_SERVICE_TARGET

  function toggle(name: string) {
    const key = name.toLowerCase()
    if (!multiple) {
      onChange(name)
      setOpen(false)
      setText('')
      return
    }
    const next = chosen.has(key) ? selected.filter((n) => n.toLowerCase() !== key) : [...selected, name]
    onChange(joinServiceTargets(next))
    if (rows[active]?.typed) setText('')
  }

  function remove(name: string) {
    onChange(joinServiceTargets(selected.filter((n) => n.toLowerCase() !== name.toLowerCase())))
  }

  function onKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (e.key === 'ArrowDown') { e.preventDefault(); setActive((a) => Math.min(a + 1, rows.length - 1)) }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActive((a) => Math.max(a - 1, 0)) }
    else if (e.key === 'Enter') {
      e.preventDefault()
      const row = rows[active]
      if (row) toggle(row.name)
    } else if (e.key === 'Backspace' && !text && multiple && selected.length) {
      remove(selected[selected.length - 1])
    }
  }

  const summary = selected.length === 0
    ? (multiple ? 'Choose services…' : 'Choose a service…')
    : multiple ? `${selected.length} ${selected.length === 1 ? 'service' : 'services'} selected` : selected[0]

  return (
    <div className="space-y-2" data-service-picker="">
      <Popover open={open} onOpenChange={(o) => { setOpen(o); if (o) window.setTimeout(() => inputRef.current?.focus(), 0) }}>
        <PopoverTrigger asChild>
          <button
            type="button"
            id={id}
            aria-label={`${ariaLabel}: ${summary}`}
            aria-invalid={invalid || tooLong || undefined}
            className={cn(
              'flex h-9 w-full items-center justify-between gap-2 rounded-md border bg-surface px-3 text-left text-sm outline-none transition-colors focus-visible:ring-2 focus-visible:ring-primary',
              invalid || tooLong ? 'border-danger' : 'border-border hover:border-primary/50',
            )}
          >
            <span className={cn('truncate', selected.length === 0 && 'text-muted')}>{summary}</span>
            <ChevronDown className="h-4 w-4 shrink-0 text-muted" aria-hidden />
          </button>
        </PopoverTrigger>
        <PopoverContent className="w-[min(92vw,480px)] p-0" onOpenAutoFocus={(e) => e.preventDefault()}>
          <div className="flex items-center gap-2 border-b border-border px-3 py-2">
            <Search className="h-4 w-4 shrink-0 text-muted" aria-hidden />
            <input
              ref={inputRef}
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={onKeyDown}
              placeholder={server ? 'Search this server’s services' : 'Search services on all servers'}
              aria-label="Search services"
              role="combobox"
              aria-expanded
              aria-controls={listId}
              aria-activedescendant={rows[active] ? `${listId}-${active}` : undefined}
              className="h-7 w-full bg-transparent text-sm outline-none placeholder:text-muted"
            />
            {names.isFetching && <Loader2 className="h-4 w-4 shrink-0 animate-spin text-muted" aria-hidden />}
          </div>
          <ul id={listId} role="listbox" aria-multiselectable={multiple} aria-label="Services" className="max-h-72 overflow-y-auto py-1">
            {rows.map((row, i) => {
              const isOn = chosen.has(row.name.toLowerCase())
              return (
                <li
                  key={`${row.typed ? 'typed:' : ''}${row.name}`}
                  id={`${listId}-${i}`}
                  role="option"
                  aria-selected={isOn}
                  onMouseEnter={() => setActive(i)}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => toggle(row.name)}
                  className={cn('flex cursor-pointer items-start gap-2 px-3 py-1.5', i === active && 'bg-surface2')}
                >
                  <span className={cn('mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border',
                    isOn ? 'border-primary bg-primary text-on-primary' : 'border-border')} aria-hidden>
                    {row.typed ? <Plus className="h-3 w-3 text-muted" /> : isOn && <Check className="h-3 w-3" />}
                  </span>
                  {row.typed ? (
                    <span className="min-w-0 text-sm">
                      Add <span className="font-medium">“{row.name}”</span>
                      <span className="block text-xs text-muted">No server reports this name yet; the rule will watch it once one does.</span>
                    </span>
                  ) : (
                    <span className="min-w-0 flex-1">
                      <span className="flex items-baseline justify-between gap-2">
                        <span className="truncate font-mono text-xs font-medium text-text">{row.name}</span>
                        <span className="shrink-0 text-2xs text-muted">
                          {row.servers.toLocaleString()} {row.servers === 1 ? 'server' : 'servers'}
                          {row.stopped > 0 && <span className="text-warning-fg"> · {row.stopped.toLocaleString()} stopped</span>}
                        </span>
                      </span>
                      <span className="flex items-baseline justify-between gap-2 text-xs text-muted">
                        <span className="truncate">{row.display_name && row.display_name !== row.name ? row.display_name : ' '}</span>
                        <span className="shrink-0">{row.category_label} · {platformText(row.platforms)}</span>
                      </span>
                    </span>
                  )}
                </li>
              )
            })}
            {!names.isLoading && rows.length === 0 && (
              <li className="px-3 py-4 text-center text-xs text-muted">
                {names.isError ? 'The service list could not be loaded. Type a service name to add it.' : q ? 'No service matches. Type the exact name to add it.' : 'No server has reported its services yet. Type a service name to add it.'}
              </li>
            )}
            {names.isLoading && <li className="px-3 py-4 text-center text-xs text-muted">Loading services…</li>}
          </ul>
          {names.data && names.data.total > items.length && (
            <p className="border-t border-border px-3 py-1.5 text-2xs text-muted">
              Showing {items.length} of {names.data.total.toLocaleString()} services: type to narrow the list.
            </p>
          )}
        </PopoverContent>
      </Popover>
      {multiple && selected.length > 0 && (
        <ul className="flex flex-wrap gap-1.5" aria-label="Selected services">
          {selected.map((n) => (
            <li key={n} className="inline-flex items-center gap-1 rounded-full border border-border bg-surface2 py-0.5 pl-2 pr-1 font-mono text-xs">
              {n}
              <button type="button" onClick={() => remove(n)} aria-label={`Remove ${n}`}
                className="rounded-full p-0.5 text-muted outline-none hover:bg-surface hover:text-text focus-visible:ring-2 focus-visible:ring-primary">
                <X className="h-3 w-3" aria-hidden />
              </button>
            </li>
          ))}
        </ul>
      )}
      {tooLong && (
        <p className="text-xs text-danger-fg" role="alert">
          These services do not fit one rule ({joined.length} of {MAX_SERVICE_TARGET} characters): split them over two rules.
        </p>
      )}
    </div>
  )
}
