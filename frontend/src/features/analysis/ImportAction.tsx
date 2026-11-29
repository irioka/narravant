import { useTranslation } from 'react-i18next'
import { CircleCheck, CircleHelp, CircleX, FileInput, LoaderCircle, OctagonX } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useImportSession } from './ImportSessionProvider'
export function ImportAction() {
  const { t } = useTranslation('analysis')
  const { session, actions } = useImportSession()
  const active = ['starting', 'running', 'cancelling'].includes(session.phase)
  const Badge = active ? LoaderCircle : session.phase === 'completed' ? CircleCheck : session.phase === 'unknown' ? CircleHelp : session.phase === 'cancelled' ? OctagonX : CircleX
  const operationTitle = t(session.operation === 'shorten' ? 'generation.shorten' : 'dialogs.importDocument')
  const label = session.phase === 'idle' ? t('dialogs.importDocument') : t('backgroundImport.statusLabel', {
    title: operationTitle, status: t(`backgroundImport.${session.phase}`),
  })
  return <><Tooltip><TooltipTrigger asChild><Button aria-label={label} onClick={() => session.phase === 'idle' ? actions.openImport() : actions.show()} size="icon" variant="ghost"><span className="relative"><FileInput />{session.phase !== 'idle' && <Badge aria-hidden className={`absolute -right-2 -top-2 size-3.5 bg-background ${active ? 'animate-spin' : ''}`} />}</span></Button></TooltipTrigger><TooltipContent>{label}</TooltipContent></Tooltip></>
}
