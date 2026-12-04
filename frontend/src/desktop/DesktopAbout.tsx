import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import license from '../../../LICENSE?raw'

import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { useLocale } from '@/i18n/LocaleProvider'
import { APP_VERSION } from '@/version'
import type { DesktopAboutInfo } from './close'

const [licenseName, , copyrightNotice] = license.split(/\r?\n/, 3)

export function DesktopAbout({ onClose }: { onClose: () => void }) {
  const { locale } = useLocale()
  const { t } = useTranslation('common')
  const japanese = locale === 'ja'
  const [info, setInfo] = useState<DesktopAboutInfo | null>()

  useEffect(() => {
    let active = true
    void window.narravantDesktop?.getAboutInfo?.().then(
      details => { if (active) setInfo(details) },
      () => { if (active) setInfo(null) },
    )
    return () => { active = false }
  }, [])

  const unavailable = info === undefined ? '' : japanese ? '取得できませんでした' : 'Unavailable'
  const close = t('actions.close')
  return (
    <Dialog open onOpenChange={open => { if (!open) onClose() }}>
      <DialogContent closeLabel={close} className="gap-5 sm:max-w-lg">
        <DialogHeader className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-left">
          <img alt="" className="row-span-2 size-10" src="/favicon.svg" />
          <DialogTitle>{japanese ? 'NARRAVANT について' : 'About NARRAVANT'}</DialogTitle>
          <DialogDescription>{japanese ? 'バージョン' : 'Version'} {APP_VERSION}</DialogDescription>
        </DialogHeader>
        <div className="grid gap-1 text-sm text-muted-foreground">
          <p>{copyrightNotice.replace('(c)', '©')}</p>
          <p>{licenseName}</p>
        </div>
        <dl className="grid gap-3 border-t pt-4 text-sm">
          <div>
            <dt className="font-medium">{japanese ? '設定ファイル' : 'Configuration file'}</dt>
            <dd className="select-text text-muted-foreground [overflow-wrap:anywhere]">{info?.configurationFile ?? unavailable}</dd>
          </div>
          <div>
            <dt className="font-medium">{japanese ? 'アプリの場所' : 'Application location'}</dt>
            <dd className="select-text text-muted-foreground [overflow-wrap:anywhere]">{info?.applicationFolder ?? unavailable}</dd>
          </div>
        </dl>
        <DialogFooter><Button onClick={onClose} variant="outline">{close}</Button></DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
