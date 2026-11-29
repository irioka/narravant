import { expect, it } from 'vitest'
import { createImportedDraftState } from './analysis-draft'
import type { ImportDraftPayload } from './import-session'

import { durationAssumptions } from './import-test-helpers'

it('excludes the temporary generation report from both document drafts', () => {
  const payload: ImportDraftPayload = {
    document_id: 'new-id', title: 'Synthetic', expected_version: null, version_id: 1,
    source_fountain: '.Room #1#\n\nA synthetic scene.',
    metadata: {}, scenes: [], analysis: { status: 'completed', turning_points: [], characters: [] },
    emotion_arc: { valence: [], tension: [], valence_vector: [], scene_mapping: [], characters: {} },
    generation_report: {
      operation: 'shorten', limit_seconds: 60, estimated_seconds: 60,
      status: 'within_limit', profile_id: 'reading-v1', assumptions: durationAssumptions,
      reason_codes: [], notes: ['A synthetic note'],
    },
  }
  const state = createImportedDraftState(payload, 'task', 'Untitled', '2026-11-19T00:00:00Z')
  expect(state.value.document_id).toBe('new-id')
  expect(state.base).not.toHaveProperty('generation_report')
  expect(state.value).not.toHaveProperty('generation_report')
  expect(payload.generation_report?.notes).toEqual(['A synthetic note'])
})
