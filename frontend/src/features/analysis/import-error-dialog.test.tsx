import { render } from '@testing-library/react'
import type { TFunction } from 'i18next'
import { describe, expect, it, vi } from 'vitest'

import { createNarravantI18n } from '@/i18n/i18n'
import { en } from '@/i18n/resources/en'
import { ja } from '@/i18n/resources/ja'
import { TaskProgressDialog } from './TaskProgressDialog'
import { importTaskRuntimeError } from './import-error'

function errorsT(locale: 'en' | 'ja') {
  return createNarravantI18n(locale).getFixedT(locale, 'errors') as TFunction<'errors'>
}

describe('Importの再試行案内', () => {
  it.each(['ja', 'en'] as const)('分析内容の検証理由と試行数を%sで表示する', (locale) => {
    const error = importTaskRuntimeError(errorsT(locale), {
      code: 'IMPORT_FAILED', message: 'PRIVATE_ANALYSIS', retryable: false,
      context: {
        reason: 'analysis_valence_length', phase: 'analyzing',
        attempt_count: 2, max_attempts: 2, expected_scene_count: 15,
      },
    })
    expect(error.message).toContain(locale === 'ja' ? '感情アークの長さが場面数と一致しません' : 'valence arc length does not match the scene count')
    expect(error.message).toContain(locale === 'ja' ? '分析の試行: 2/2回' : 'Analysis attempts: 2/2')
    expect(error.message).toContain(locale === 'ja' ? '対象: 15場面' : 'Expected scenes: 15')
    expect(error.message).not.toContain('PRIVATE_')
  })

  it.each(['ja', 'en'] as const)('計画の参照対応不正と計画試行数を%sで表示する', (locale) => {
    const error = importTaskRuntimeError(errorsT(locale), {
      code: 'ADAPTATION_VERIFICATION_FAILED', message: 'PRIVATE_PROVIDER_MESSAGE', retryable: false,
      context: {
        reason: 'plan_source_coverage', phase: 'planning', scene_number: 2,
        attempt_count: 2, max_attempts: 2, source_id: 'PRIVATE_SOURCE_ID',
      },
    })
    expect(error.message).toContain(locale === 'ja' ? '場面と原文範囲の対応' : 'scene and source ranges')
    expect(error.message).toContain(locale === 'ja' ? '計画の試行: 2/2回' : 'Plan attempts: 2/2')
    expect(error.message).not.toContain('PRIVATE_')
  })

  it('計画の不正な試行数は表示しない', () => {
    const error = importTaskRuntimeError(errorsT('en'), {
      code: 'ADAPTATION_VERIFICATION_FAILED', message: 'PRIVATE_MESSAGE', retryable: false,
      context: { reason: 'plan_source_coverage', phase: 'planning', attempt_count: 'PRIVATE_COUNT', max_attempts: 2 },
    })
    expect(error.message).not.toContain('Plan attempts:')
    expect(error.message).not.toContain('PRIVATE_')
  })

  it.each(['ja', 'en'] as const)('整合性検証の停止理由・場面・改稿回数を%sで表示する', (locale) => {
    const error = importTaskRuntimeError(errorsT(locale), {
      code: 'ADAPTATION_VERIFICATION_FAILED',
      message: 'PRIVATE_PROVIDER_DESCRIPTION',
      retryable: false,
      context: {
        reason: 'major_issues_after_revision', scene_number: 2,
        revision_count: 2, max_retries: 2, issue_types: ['event_omission'],
      },
    })
    expect(error.message).toContain(locale === 'ja' ? '場面2' : 'Scene 2')
    expect(error.message).toContain(locale === 'ja' ? '2/2回' : '2/2 retries')
    expect(error.message).toContain(locale === 'ja' ? '重要な出来事の欠落' : 'missing important events')
    expect(error.message).toContain(locale === 'ja' ? '重大な問題が残っています' : 'major issues remain')
    expect(error.message).not.toContain('PRIVATE_')
  })

  it('旧サーバーのcontextなしエラーでもコードに対応する理由を表示する', () => {
    expect(importTaskRuntimeError(errorsT('ja'), {
      code: 'ADAPTATION_VERIFICATION_FAILED', message: 'PRIVATE_MESSAGE', retryable: false,
    }).message).toBe(ja.errors.codes.ADAPTATION_VERIFICATION_FAILED)
  })

  it.each([
    ['ja', 'トークン上限', '場面3'],
    ['en', 'token limit', 'Scene 3'],
  ] as const)('場面照合の出力上限と場面番号を%sで表示する', (locale, limit, scene) => {
    const error = importTaskRuntimeError(errorsT(locale), {
      code: 'ADAPTATION_VERIFICATION_FAILED', message: 'PRIVATE_VERIFICATION_TEXT', retryable: false,
      context: { reason: 'verification_output_limit', phase: 'verifying', scene_number: 3 },
    })
    expect(error.message).toContain(limit)
    expect(error.message).toContain(scene)
    expect(error.message).not.toContain('PRIVATE_')
  })

  it.each([
    ['ja', 0, '場面を認識できませんでした'],
    ['en', 0, 'No scene could be read'],
    ['ja', 2, '生成結果に2場面'],
    ['en', 2, 'generated text contained 2'],
  ] as const)('認識した場面数を%sで表示する (%d)', (locale, parsedSceneCount, expected) => {
    const error = importTaskRuntimeError(errorsT(locale), {
      code: 'ADAPTATION_VERIFICATION_FAILED', message: 'PRIVATE_MESSAGE', retryable: false,
      context: { reason: 'scene_count_mismatch', scene_number: 1, parsed_scene_count: parsedSceneCount },
    })
    expect(error.message).toContain(expected)
    expect(error.message).not.toContain('PRIVATE_MESSAGE')
  })

  it.each(['ja', 'en'] as const)('場面の構造不一致と再試行の上限を%sで表示する', (locale) => {
    const error = importTaskRuntimeError(errorsT(locale), {
      code: 'ADAPTATION_VERIFICATION_FAILED', message: 'PRIVATE_MESSAGE', retryable: false,
      context: { reason: 'scene_heading_mismatch', scene_number: 1, revision_count: 2, max_retries: 2 },
    })
    expect(error.message).toContain(locale === 'ja' ? '見出しが計画と一致しません' : 'heading did not match the plan')
    expect(error.message).toContain(locale === 'ja' ? '場面1' : 'Scene 1')
    expect(error.message).toContain(locale === 'ja' ? '2/2回' : '2/2 retries')
    expect(error.message).not.toContain('PRIVATE_MESSAGE')
  })

  it('未知の停止理由を本文として表示しない', () => {
    const error = importTaskRuntimeError(errorsT('ja'), {
      code: 'ADAPTATION_VERIFICATION_FAILED', message: 'PRIVATE_MESSAGE', retryable: false,
      context: { reason: 'PRIVATE_REASON', scene_number: 'PRIVATE_SCENE' },
    })
    expect(error.message).toBe(ja.errors.codes.ADAPTATION_VERIFICATION_FAILED)
    expect(error.message).not.toContain('PRIVATE_')
  })

  it('Geminiの再試行可能な失敗では進捗dialogを閉じ、現在のlocaleで再Importを案内する', () => {
    const error = importTaskRuntimeError(errorsT('ja'), {
      code: 'IMPORT_FAILED',
      message: 'backend message',
      retryable: true,
    })
    const { container } = render(
      <TaskProgressDialog
        now={Date.now()}
        onCancel={vi.fn()}
        onDismiss={vi.fn()}
        task={{
          operation: 'import',
          phase: 'classifying',
          percentage: 30,
          startedAt: Date.now(),
          terminal: 'error',
        }}
      />,
    )

    expect(container).toBeEmptyDOMElement()
    expect(error).toEqual({
      title: ja.errors.titles.operation,
      message: ja.errors.codes.IMPORT_FAILED_retryable,
    })
  })

  it('英語localeでは英語の案内を返す', () => {
    const error = importTaskRuntimeError(errorsT('en'), {
      code: 'IMPORT_FAILED',
      message: 'backend message',
      retryable: true,
    })
    expect(error).toEqual({
      title: en.errors.titles.operation,
      message: en.errors.codes.IMPORT_FAILED_retryable,
    })
  })

  it('再試行不能な失敗ではIMPORT_FAILEDの案内を返す', () => {
    const error = importTaskRuntimeError(errorsT('ja'), {
      code: 'IMPORT_FAILED',
      message: 'backend message',
      retryable: false,
    })
    expect(error).toEqual({
      title: ja.errors.titles.operation,
      message: ja.errors.codes.IMPORT_FAILED,
    })
  })
})
