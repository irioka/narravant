import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Progress } from '@/components/ui/progress'
import { localizeUiError } from '@/i18n/errors'
import { useImportSession } from './ImportSessionProvider'
import { importTaskRuntimeError } from './import-error'
import type { ImportDraftPayload } from './import-session'
function GenerationReport({ report }: { report: NonNullable<ImportDraftPayload['generation_report']> }) {
  const { t } = useTranslation('analysis')
  const format = (seconds: number) => t('generation.minutesSeconds', {
    minutes: Math.floor(seconds / 60), seconds: String(seconds % 60).padStart(2, '0'),
  })
  const reasons = report.reason_codes.filter((code) => code !== 'already_within_limit' && code !== 'time_limit_not_met')
  return (
    <section className="space-y-2 rounded-lg border p-3 text-sm" aria-label={t('generation.estimatedPlayback')}>
      {report.estimated_seconds !== null && (
        <dl className="grid grid-cols-[1fr_auto] gap-x-4">
          <dt>{t('generation.estimatedPlayback')}</dt>
          <dd>{format(report.estimated_seconds)}</dd>
        </dl>
      )}
      {report.status !== 'within_limit' && (
        <p role="alert" className="text-destructive">{t(`generation.report.${report.status}`)}</p>
      )}
      {report.status !== 'within_limit' && reasons.length > 0 && (
        <ul className="list-disc space-y-1 pl-5">
          {reasons.map((code) => <li key={code}>{t(`generation.reasons.${code}`)}</li>)}
        </ul>
      )}
    </section>
  )
}

export function ImportTaskDialog({ onOpenResult, blockedReason }: { onOpenResult: (operationId: string) => void; blockedReason?: string }) {
  const { t } = useTranslation(['analysis', 'common', 'importExport'])
  const { t: errorT } = useTranslation('errors')
  const { session, actions } = useImportSession()
  const shortening = session.operation === 'shorten'
  const [now, setNow] = useState(Date.now)
  const [discardOpen, setDiscardOpen] = useState(false)
  const active = ['starting', 'running', 'cancelling', 'unknown'].includes(session.phase)
  useEffect(() => {
    if (!active) return
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [active])
  const percentage = session.phase === 'completed' ? 100 : session.progress?.percentage ?? 0
  const terminal = ['completed', 'cancelled', 'failed'].includes(session.phase)
  const receivedCharacters = session.progress?.received_characters
  const waitingForResponse = session.phase === 'running' && receivedCharacters === 0
  const progressPhase = session.progress?.phase ?? 'queued'
  const phaseLabel = session.phase === 'running'
    ? t(`importExport:phase.${progressPhase === 'building_plot_graph' ? 'buildingPlotGraph' : progressPhase}`)
    : session.phase === 'cancelling' ? t('analysis:backgroundImport.cancelling')
      : session.phase === 'idle' ? '' : t(`analysis:backgroundImport.${session.phase}Label`)
  const code = session.failure?.kind === 'task' ? session.failure.event.code : session.failure?.code
  const shorteningError = shortening && code === 'IMPORT_FAILED'
    ? t(session.failure?.kind === 'task' && session.failure.event.retryable
      ? 'analysis:generation.shorteningRetryable' : 'analysis:generation.shorteningFailed')
    : shortening && code === 'PROCESS_RESTARTED' ? t('analysis:generation.shorteningRestarted') : undefined
  const failure = session.failure?.kind === 'task'
    ? importTaskRuntimeError(errorT, session.failure.event, shorteningError)
    : code ? { message: shorteningError ?? localizeUiError(errorT, { code }).message } : undefined
  const report = session.pendingResult?.generation_report
  return <><Dialog open={session.dialogOpen && session.phase !== 'idle'} onOpenChange={(open) => { if (!open) { actions.hide(); setDiscardOpen(false) } }}><DialogContent className="max-h-[90dvh] overflow-y-auto" aria-describedby={undefined} closeLabel={t(shortening ? 'analysis:generation.closeShortening' : 'analysis:backgroundImport.closeDialog')}><DialogHeader><DialogTitle>{t(shortening ? 'analysis:generation.shorten' : 'analysis:dialogs.importDocument')}</DialogTitle></DialogHeader>
    <div className="space-y-2">
      <p className="min-h-10">{phaseLabel} — {percentage}%</p>
      <Progress aria-label={t(shortening ? 'analysis:generation.shorteningProgress' : 'analysis:backgroundImport.progress')} value={percentage} />
      <output className="block min-h-5">
        {waitingForResponse ? t('analysis:backgroundImport.waitingForResponse')
          : !terminal && receivedCharacters ? receivedCharacters.toLocaleString() : ''}
      </output>
    </div>
    {session.startedAt !== undefined && <p className="text-xs text-muted-foreground">{t('analysis:backgroundImport.elapsed', { seconds: Math.max(0, Math.floor(((session.finishedAt ?? now) - session.startedAt) / 1000)) })}</p>}
    {failure && <p role="alert">{failure.message}</p>}
    {session.phase === 'unknown' && <p>{t(session.taskId ? 'analysis:backgroundImport.unknownWithId' : 'analysis:backgroundImport.unknownWithoutId')}</p>}
    {session.actionError && <p role="alert">{t(`analysis:backgroundImport.${session.actionError}`)}</p>}
    {blockedReason && session.phase === 'completed' && <p role="status">{blockedReason}</p>}
    {session.phase === 'completed' && report && <GenerationReport report={report} />}
    <DialogFooter className="flex-wrap">
      {active && <Button disabled={session.cancelIntent || !session.taskId && session.phase === 'unknown'} onClick={actions.askCancel} variant="outline">{t(session.cancelIntent ? 'analysis:backgroundImport.cancelling' : 'common:actions.cancel')}</Button>}
      {session.phase === 'unknown' && session.taskId && <Button onClick={() => void actions.reconnect()}>{t('analysis:backgroundImport.reconnect')}</Button>}
      {session.phase === 'completed' && <><Button disabled={session.discardPending} onClick={() => setDiscardOpen(true)} variant="outline">{t('analysis:backgroundImport.discard')}</Button><Button disabled={session.discardPending || Boolean(blockedReason)} onClick={() => { if (session.operationId) onOpenResult(session.operationId) }}>{t('analysis:backgroundImport.open')}</Button></>}
      {['failed', 'cancelled'].includes(session.phase) && <Button onClick={actions.acknowledgeTerminal}>{t('common:actions.ok')}</Button>}
      <Button onClick={actions.hide} variant="outline">{t('common:actions.close')}</Button>
    </DialogFooter></DialogContent></Dialog>
    <AlertDialog open={session.cancelConfirmationOpen} onOpenChange={(open) => { if (!open) actions.dismissCancel() }}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>{t(shortening ? 'analysis:generation.cancelShorteningTitle' : 'analysis:backgroundImport.cancelTitle')}</AlertDialogTitle><AlertDialogDescription>{t(shortening ? 'analysis:generation.cancelShorteningDescription' : 'analysis:backgroundImport.cancelDescription')}</AlertDialogDescription></AlertDialogHeader><AlertDialogFooter><AlertDialogCancel>{t(shortening ? 'analysis:generation.continueShortening' : 'analysis:backgroundImport.continue')}</AlertDialogCancel><AlertDialogAction onClick={() => void actions.confirmCancel()}>{t(shortening ? 'analysis:generation.confirmCancelShortening' : 'analysis:backgroundImport.confirmCancel')}</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog>
    <AlertDialog open={discardOpen && session.phase === 'completed'} onOpenChange={setDiscardOpen}><AlertDialogContent><AlertDialogHeader><AlertDialogTitle>{t(shortening ? 'analysis:generation.discardShorteningTitle' : 'analysis:backgroundImport.discardTitle')}</AlertDialogTitle><AlertDialogDescription>{t(shortening ? 'analysis:generation.discardShorteningDescription' : 'analysis:backgroundImport.discardDescription')}</AlertDialogDescription></AlertDialogHeader><AlertDialogFooter><AlertDialogCancel>{t('common:actions.cancel')}</AlertDialogCancel><AlertDialogAction onClick={() => { if (session.operationId) void actions.discardResult(session.operationId); setDiscardOpen(false) }}>{t('common:actions.discard')}</AlertDialogAction></AlertDialogFooter></AlertDialogContent></AlertDialog>
  </>
}
