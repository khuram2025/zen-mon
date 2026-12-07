import { useAllowedPages } from '@/stores/auth'
import { Link } from 'react-router-dom'
import { Tags } from 'lucide-react'
import { Button } from '@/components/ui/Button'
import { type TagModule } from '@/hooks/useTags'

export function ModuleTagsLink({ module }: { module: TagModule }) {
  const base = module === 'network' ? 'devices' : module
  const path = '/' + base + '/tags'
  const allowed = useAllowedPages()
  if (allowed && !allowed.has(path)) return null
  return <Button asChild variant="outline" size="sm">
    <Link to={path}><Tags className="h-3.5 w-3.5" />Tags</Link>
  </Button>
}
