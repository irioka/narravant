import { useTranslation } from 'react-i18next'
import { Scissors } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { normalizeShorteningTitle, type ShorteningSnapshot } from './generation-input'
import { useImportSession } from './ImportSessionProvider'

export function ShortenAction({ sourceKey, title, sourceFountain }: ShorteningSnapshot) {
  const { t } = useTranslation('analysis')
  const { session, actions } = useImportSession()
  if (!sourceFountain.trim()) return null

  const label = t('generation.shorten')
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          aria-label={label}
          disabled={session.phase !== 'idle'}
          onClick={() => {
            const normalized = normalizeShorteningTitle(title)
            actions.openShortening({
              sourceKey,
              title: normalized === '' ? t('import.defaultTitle') : normalized ?? title,
              sourceFountain,
            })
          }}
          size="icon"
          variant="ghost"
        >
          <Scissors />
        </Button>
      </TooltipTrigger>
      <TooltipContent>{label}</TooltipContent>
    </Tooltip>
  )
}
