import { useTranslation } from 'react-i18next'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Progress } from '@/components/ui/progress'
import { progressPhaseLabel, type DisplayProgressPhase } from './progress-phase'

export type TaskOperation = 'import' | 'reanalyze'
export type TaskTerminalState = 'completed' | 'error' | 'cancelled'

export interface TaskProgressState {
  taskId?: string
  operation: TaskOperation
  phase: DisplayProgressPhase
  percentage: number
  startedAt: number
  receivedCharacters?: number | null
  cancelRequestPending?: boolean
  terminal?: TaskTerminalState
}

export interface TaskProgressDialogProps {
  now: number
  onCancel: () => void
  onDismiss: () => void
  task?: TaskProgressState
}

function formatElapsedTime(totalSeconds: number): string {
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  return `${minutes}:${String(seconds).padStart(2, '0')}`
}

export function TaskProgressDialog({ now, onCancel, onDismiss, task }: TaskProgressDialogProps) {
  const { t, i18n } = useTranslation(['importExport', 'common', 'analysis'])
  if (!task || task.terminal === 'error') return null

  const elapsedSeconds = Math.max(0, Math.floor((now - task.startedAt) / 1000))
  const isActive = Boolean(task.taskId && !task.terminal)
  const isCancelling = task.cancelRequestPending === true || task.phase === 'cancelling'
  const locale = i18n.language === 'ja' ? 'ja' : 'en'
  const title = t(task.operation === 'import' ? 'progress.importTitle' : 'progress.reanalyzeTitle')
  const operation = t(task.operation === 'import' ? 'common:actions.import' : 'analysis:dialogs.reanalyzeTitle')

  return (
    <Dialog
      onOpenChange={(open) => {
        if (!open && task.terminal) onDismiss()
      }}
      open
    >
      <DialogContent className="sm:max-w-md" showCloseButton={false}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription className="sr-only">
            {t('progress.description', { operation })}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-2 py-3">
          <div className="flex items-center justify-between gap-4 text-sm">
            <span>{progressPhaseLabel(task.phase, locale)}</span>
            <span className="shrink-0 tabular-nums">{task.percentage}%</span>
          </div>
          <Progress aria-label={t('progress.taskProgress')} value={task.percentage} />
          <div className="grid grid-cols-[1fr_auto] items-end gap-4 text-xs text-muted-foreground">
            <dl className="grid grid-cols-2 gap-4">
              <div>
                <dt>{t('progress.startTime')}</dt>
                <dd>{new Date(task.startedAt).toLocaleTimeString(locale, { timeStyle: 'medium' })}</dd>
              </div>
              <div>
                <dt>{t('progress.elapsedTime')}</dt>
                <dd className="tabular-nums">{formatElapsedTime(elapsedSeconds)}</dd>
              </div>
            </dl>
            {task.receivedCharacters != null && (
              <output
                aria-label={t('progress.receivedCharacters')}
                className="text-right tabular-nums"
              >
                {task.receivedCharacters.toLocaleString(locale)}
              </output>
            )}
          </div>
        </div>
        {(isActive || task.terminal) && (
          <DialogFooter>
            {isActive ? (
              <Button disabled={isCancelling} onClick={onCancel} variant="outline">
                {t(isCancelling ? 'progress.cancelling' : 'common:actions.cancel')}
              </Button>
            ) : (
              <Button onClick={onDismiss}>{t('common:actions.close')}</Button>
            )}
          </DialogFooter>
        )}
      </DialogContent>
    </Dialog>
  )
}
