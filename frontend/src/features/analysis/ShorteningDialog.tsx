import { useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import {
  generationInstructionsValid, normalizeShorteningTitle, parseDurationMinutes, shorteningSourceProblem,
  type ShorteningComposer,
} from './generation-input'
import type { ImportSessionActions } from './import-session'

export function ShorteningDialog({
  composer, actions,
}: {
  composer: ShorteningComposer
  actions: ImportSessionActions
}) {
  const { t } = useTranslation(['analysis', 'common'])
  const options = composer.defaults.status === 'ready' ? composer.defaults.options : undefined
  const duration = options && parseDurationMinutes(
    composer.limitText, options.min_duration_minutes, options.max_duration_minutes,
  )
  const titleValid = Boolean(normalizeShorteningTitle(composer.snapshot.title))
  const sourceProblem = useMemo(
    () => options && shorteningSourceProblem(composer.snapshot.sourceFountain, options),
    [composer.snapshot.sourceFountain, options],
  )
  const instructionsValid = options && generationInstructionsValid(composer.instructions, options.max_instructions_characters)
  return (
    <Dialog open onOpenChange={(open) => { if (!open) actions.closeComposer(composer.id) }}>
      <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-xl" aria-describedby={undefined} closeLabel={t('common:actions.close')}>
        <DialogHeader>
          <DialogTitle>{t('analysis:generation.shorten')}</DialogTitle>
        </DialogHeader>
        <form className="space-y-4" onSubmit={(event) => { event.preventDefault(); void actions.submitComposer(composer.id) }}>
          {!titleValid && <p role="alert">{t('analysis:generation.titleError')}</p>}
          {sourceProblem && <p role="alert">{t(`analysis:generation.${sourceProblem}`)}</p>}
          <div className="space-y-2">
            <label className="text-sm font-medium" htmlFor="shortening-duration">{t('analysis:generation.targetMinutes')}</label>
            <Input
              id="shortening-duration" inputMode="numeric" value={composer.limitText}
              onChange={(event) => actions.updateComposer(composer.id, { kind: 'shorten', limitText: event.target.value })}
            />
            {options && duration === undefined && composer.limitText && (
              <p role="alert">{t('analysis:generation.invalidDuration', {
                min: options.min_duration_minutes, max: options.max_duration_minutes,
              })}</p>
            )}
          </div>
          <div className="space-y-2">
            <label className="text-sm font-medium" htmlFor="shortening-instructions">{t('analysis:generation.instructions')}</label>
            <Textarea
              id="shortening-instructions"
              rows={6}
              className="max-h-[45dvh] resize-y field-sizing-fixed"
              value={composer.instructions}
              placeholder={t('analysis:generation.instructionsPlaceholder')}
              onChange={(event) => actions.updateComposer(composer.id, { kind: 'shorten', instructions: event.target.value })}
            />
            {options && !instructionsValid && <p role="alert">{t('analysis:generation.instructionsError', {
              max: options.max_instructions_characters,
            })}</p>}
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
            <Button type="submit" disabled={duration === undefined || !titleValid || !instructionsValid || Boolean(sourceProblem)}>
              {t('analysis:generation.generate')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
