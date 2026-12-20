import { CircleHelp, Library, Settings } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { useVoiceLibrary } from '@/features/analysis/VoiceLibraryProvider'
import { useLocale } from '@/i18n/LocaleProvider'
import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'

import { LanguageToggle } from '@/i18n/LanguageToggle'
import { APP_VERSION } from '@/version'

interface NarravantHeaderProps {
  actions?: ReactNode
}

export function NarravantHeader({ actions }: NarravantHeaderProps) {
  const { t } = useTranslation(['common', 'analysis'])
  const { openManagement } = useVoiceLibrary()
  const { locale } = useLocale()
  const helpLabel = locale === 'ja' ? 'オンラインヘルプ（日本語）' : 'Online Help (English)'
  const desktop = window.narravantDesktop
  const voices = <Button aria-label={t('analysis:voices.manageVoices')} title={t('analysis:voices.manageVoices')} onClick={openManagement} size="icon" variant="ghost"><Library /></Button>

  if (desktop) return (
    <header className="flex h-10 shrink-0 items-center justify-between border-y border-border bg-card px-3">
      <div className="flex min-w-0 items-center gap-1">{actions}</div>
      <div className="flex items-center gap-1">
        {voices}
        <Button aria-label={t('actions.settings')} title={t('actions.settings')} onClick={() => { void desktop.openSettings() }} size="icon" variant="ghost"><Settings /></Button>
      </div>
    </header>
  )

  return (
    <header className="grid h-10 shrink-0 grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] items-center gap-3 border-b bg-card px-3">
      <div className="flex min-w-0 items-center gap-1">{actions}</div>
      <div className="flex items-center justify-center gap-1.5">
        <span className="font-brand text-xl font-semibold tracking-[0.01em]">{t('app.brand')}</span>
        <span className="text-[10px] font-medium tracking-normal text-muted-foreground">v{APP_VERSION}</span>
      </div>
      <div className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)_auto] items-center">
        <div className="col-start-2 flex justify-center"><LanguageToggle /></div>
        <div className="col-start-4 flex">{voices}
          <Button asChild size="icon" variant="ghost">
            <a aria-label={helpLabel} title={helpLabel} href={`https://irioka.github.io/narravant/${locale}/`} target="_blank" rel="noopener noreferrer"><CircleHelp /></a>
          </Button>
        </div>
      </div>
    </header>
  )
}
