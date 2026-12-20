import { resources } from '@/i18n/catalog'
import { taskProgressEventSchema } from '@/api/generated/task-events'
import type { z } from 'zod'

export type TaskProgressPhase = z.infer<typeof taskProgressEventSchema>['phase']
export type DisplayProgressPhase = TaskProgressPhase | 'completed' | 'cancelled'

export function progressPhaseLabel(phase: DisplayProgressPhase, locale: 'en' | 'ja'): string {
  const phases = resources[locale].importExport.phase
  const key = phase === 'building_plot_graph' ? 'buildingPlotGraph' : phase
  if (!Object.hasOwn(phases, key)) {
    throw new Error(`Unknown progress phase: ${String(phase)}`)
  }
  return phases[key]
}
