import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { localizeUiError } from '@/i18n/errors'
import {
  generationInstructionsValid, getDroppedImportFile, IMPORT_FILE_ACCEPT, importFileProblem, isJsonImportFile,
  parseDurationMinutes,
  type ImportComposer,
} from './generation-input'
import type { ImportSessionActions } from './import-session'

export function ImportDialog({ composer, actions }: { composer: ImportComposer; actions: ImportSessionActions }) {
  const { t } = useTranslation(['analysis', 'common'])
  const { t: errorT } = useTranslation('errors')
  const fileInput = useRef<HTMLInputElement>(null)
  const [dropError, setDropError] = useState<'dropSingleFile' | 'dropDirectory' | 'dropUsePicker'>()
  const options = composer.defaults.status === 'ready' ? composer.defaults.options : undefined
  const isJson = isJsonImportFile(composer.file)
  const minutes = options && parseDurationMinutes(
    composer.limitText, options.min_duration_minutes, options.max_duration_minutes,
  )
  const fileError = composer.file && importFileProblem(composer.file, options?.max_upload_bytes)
  const instructionsValid = options && generationInstructionsValid(composer.instructions, options.max_instructions_characters)
  const canSubmit = options && composer.file && !fileError && (isJson || (minutes !== undefined && instructionsValid))

  useEffect(() => {
    const preventFileNavigation = (event: DragEvent) => {
      if (event.dataTransfer?.types?.includes('Files')) event.preventDefault()
    }
    window.addEventListener('dragover', preventFileNavigation, true)
    window.addEventListener('drop', preventFileNavigation, true)
    return () => {
      window.removeEventListener('dragover', preventFileNavigation, true)
      window.removeEventListener('drop', preventFileNavigation, true)
    }
  }, [])

  function selectFile(file: File) {
    setDropError(undefined)
    actions.updateComposer(composer.id, { kind: 'import', file })
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open) actions.closeComposer(composer.id) }}>
      <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-xl" closeLabel={t('common:actions.close')}>
        <DialogHeader>
          <DialogTitle>{t('analysis:dialogs.importDocument')}</DialogTitle>
        </DialogHeader>
        <form className="space-y-4" onSubmit={(event) => { event.preventDefault(); void actions.submitComposer(composer.id) }}>
          <div
            className="space-y-2 rounded-lg border border-dashed p-4"
            onDrop={(event) => {
              event.preventDefault()
              const result = getDroppedImportFile(event.dataTransfer)
              if ('file' in result) selectFile(result.file)
              else setDropError(result.error)
            }}
          >
            <Button type="button" variant="outline" onClick={() => fileInput.current?.click()}>
              {t('analysis:generation.chooseFile')}
            </Button>
            <input
              ref={fileInput}
              id="analysis-document-import"
              type="file"
              className="hidden"
              aria-label={t('analysis:generation.sourceFile')}
              accept={IMPORT_FILE_ACCEPT}
              onChange={(event) => {
                const file = event.target.files?.[0]
                if (file) selectFile(file)
                event.target.value = ''
              }}
            />
            <DialogDescription className="wrap-anywhere">
              {composer.file?.name ?? t('analysis:generation.chooseFileHint')}
            </DialogDescription>
            {dropError && <p role="alert">{t(`analysis:generation.${dropError}`)}</p>}
            {fileError && <p role="alert">{localizeUiError(errorT, { code: fileError }).message}</p>}
          </div>
          <div className="space-y-2">
            <div className="flex items-center justify-between gap-3">
              <label className="text-sm font-medium" htmlFor="import-duration-limit">{t('analysis:generation.limitMinutes')}</label>
              <Input
                id="import-duration-limit"
                className="w-24 shrink-0"
                type="text"
                inputMode="numeric"
                disabled={isJson}
                value={isJson ? '' : composer.limitText}
                onChange={(event) => {
                  const limitText = event.target.value
                  if (!/[^0-9]/.test(limitText)) actions.updateComposer(composer.id, { kind: 'import', limitText })
                }}
              />
            </div>
            {!isJson && options && minutes === undefined && composer.limitText && (
              <p role="alert">{t('analysis:generation.invalidDuration', {
                min: options.min_duration_minutes, max: options.max_duration_minutes,
              })}</p>
            )}
          </div>
          <div className="space-y-2">
            <label className="text-sm font-medium" htmlFor="import-instructions">{t('analysis:generation.instructions')}</label>
            <Textarea
              id="import-instructions"
              rows={6}
              className="max-h-[45dvh] resize-y field-sizing-fixed"
              disabled={isJson}
              value={isJson ? '' : composer.instructions}
              placeholder={isJson ? undefined : t('analysis:generation.importInstructionsPlaceholder')}
              onChange={(event) => actions.updateComposer(composer.id, { kind: 'import', instructions: event.target.value })}
            />
            {!isJson && options && !instructionsValid && (
              <p role="alert">{t('analysis:generation.instructionsError', { max: options.max_instructions_characters })}</p>
            )}
          </div>
          {composer.defaults.status === 'loading' && <p role="status">{t('analysis:generation.loadingOptions')}</p>}
          {composer.defaults.status === 'error' && (
            <div className="space-y-2">
              <p role="alert">{t('analysis:generation.optionsError')}</p>
              <Button type="button" variant="outline" onClick={() => void actions.retryComposerOptions(composer.id)}>
                {t('analysis:generation.retry')}
              </Button>
            </div>
          )}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => actions.closeComposer(composer.id)}>
              {t('common:actions.cancel')}
            </Button>
            <Button type="submit" disabled={!canSubmit}>
              {t('analysis:generation.startImport')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
