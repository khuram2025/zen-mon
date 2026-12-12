/** Shared by Inventory › Patches and the server page (docs/patch-inventory.md). */

/** The title when the server reported one; otherwise the description, with the title marked as not reported. */
export function patchName(r: { title: string | null; description: string | null }): { text: string; note: string | null } {
  if (r.title) return { text: r.title, note: null }
  return { text: r.description || 'Update', note: 'Title not reported by the server' }
}
