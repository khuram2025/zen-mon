export const interfaceStates: Record<number, string> = {
  1: 'Up', 2: 'Down', 3: 'Testing', 4: 'Unknown', 5: 'Dormant', 6: 'Not present', 7: 'Lower layer down',
}

export function interfaceCondition(operator: string, threshold: number) {
  const label = interfaceStates[threshold]
  if (['=', '==', 'eq'].includes(operator) && label) return 'Interface ' + label.toLowerCase()
  if (['!=', 'neq'].includes(operator) && label) return 'Interface is not ' + label.toLowerCase()
  return 'Interface state ' + operator + ' ' + threshold
}
