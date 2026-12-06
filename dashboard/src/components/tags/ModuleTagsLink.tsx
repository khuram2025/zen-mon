import { Link } from 'react-router-dom'
import { Tags } from 'lucide-react'
import { Button } from '@/components/ui/Button'
import { type TagModule } from '@/hooks/useTags'

export function ModuleTagsLink({ module }: { module: TagModule }) {
  const base = module === 'network' ? 'devices' : module
  return <Button asChild variant="outline" size="sm">
    <Link to={'/' + base + '/tags'}><Tags className="h-3.5 w-3.5" />Tags</Link>
  </Button>
}
