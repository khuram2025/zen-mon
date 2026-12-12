import { Check } from 'lucide-react'
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger,
} from '@/components/ui/DropdownMenu'
import { btnClass } from '@/components/services/design'

export type FilterOption = { value: string; label: string; hint?: string }

/** A "Status: All" button that opens its choices (the board's filter row). */
export function FilterMenu({ label, value, options, onSelect, title }: {
  label: string
  value: string
  options: FilterOption[]
  onSelect: (value: string) => void
  title?: string
}) {
  const current = options.find((o) => o.value === value)
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button type="button" className={btnClass(false)} aria-label={`${label}: ${current?.label ?? value}`} title={title}>
          {label}: <b className="font-semibold text-text">{current?.label ?? value}</b>
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="max-h-[60vh] min-w-[200px] overflow-y-auto">
        {options.map((o) => (
          <DropdownMenuItem key={o.value} onSelect={() => onSelect(o.value)} aria-checked={o.value === value} role="menuitemradio">
            <Check className={o.value === value ? 'opacity-100' : 'opacity-0'} aria-hidden />
            <span className="flex flex-col">
              <span>{o.label}</span>
              {o.hint && <span className="text-xs text-muted">{o.hint}</span>}
            </span>
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
