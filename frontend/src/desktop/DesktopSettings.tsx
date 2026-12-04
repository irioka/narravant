import { useEffect, useState, type FormEvent } from 'react'

import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { useLocale } from '@/i18n/LocaleProvider'

type CredentialStatus =
  | { status: 'missing' | 'unavailable' | 'unreadable' }
  | { status: 'configured'; length: number }
type EffectiveModels = { text: string; voice: string; overrides: [string, string][] }
type CredentialResult = CredentialStatus | { code: string }

declare global {
  interface Window {
    narravantSettings?: {
      closeSettings(): Promise<void>
      getCredentialStatus(): Promise<CredentialStatus>
      setGeminiKey(key: string): Promise<CredentialResult>
      clearGeminiKey(): Promise<CredentialResult>
      getEffectiveModels(): Promise<EffectiveModels | null>
      openConfigDirectory(): Promise<boolean>
      restartWorkspace(): Promise<boolean>
    }
  }
}

const copy = {
  title: ['Settings', '設定'],
  key: ['Gemini API key', 'Gemini API キー'],
  pricing: ['AI-assisted import and text-to-speech incur Gemini API charges.', 'AI を使う Import や TTS には、Gemini API の料金がかかります。'],
  missing: ['No key set.', 'キーは未設定です。'],
  configured: ['A saved API key is configured.', '保存済みの API キーあり'],
  unavailable: ['Secure storage is unavailable.', 'OS の鍵保護を利用できません。'],
  unreadable: ['The stored key could not be read.', '保存済みのキーを復号できませんでした。'],
  save: ['Save key', 'キーを保存'],
  remove: ['Remove key', 'キーを削除'],
  models: ['Effective models', '適用中のモデル'],
  text: ['Text generation', '文章生成'],
  voice: ['Voice and speech', '声と音声合成'],
  config: ['Open configuration folder', '設定フォルダーを開く'],
  configHelp: [
    'Settings written in config.yaml override the bundled defaults after restart. If the file starts with {}, change that line to # {} before adding settings.',
    'config.yaml に書いた項目は、再起動後に同梱の初期値を上書きします。先頭行が {} の場合、設定を追加する前にその行を # {} にしてください。',
  ],
  restart: ['Restart', '再起動'],
  close: ['Close', '閉じる'],
  saved: ['Key saved.', 'キーを保存しました。'],
  removed: ['Key removed.', 'キーを削除しました。'],
  configFailed: ['Could not open the configuration folder.', '設定フォルダーを開けませんでした。'],
  restartCancelled: ['Restart was not completed.', '再起動しませんでした。'],
  CREDENTIAL_INVALID: ['Enter an API key without spaces.', '空白を含まない API キーを入力してください。'],
  CREDENTIAL_UNAVAILABLE: ['Could not change the key. Check secure storage and retry.', 'キーを変更できませんでした。OS の鍵保護を確認して再試行してください。'],
  CREDENTIAL_SAVE_FAILED: ['Could not save the key.', 'キーを保存できませんでした。'],
  CREDENTIAL_RECOVERY_REQUIRED: ['Restart to finish applying the saved key.', '保存済みのキーを反映するため、アプリを再起動してください。'],
} as const

export function DesktopSettings() {
  const bridge = window.narravantSettings!
  const { locale } = useLocale()
  const label = (id: keyof typeof copy) => copy[id][locale === 'ja' ? 1 : 0]
  const [credential, setCredential] = useState<CredentialStatus>()
  const [models, setModels] = useState<EffectiveModels | null>(null)
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState<keyof typeof copy>()
  const status = credential?.status
  const hasSavedKey = credential?.status === 'configured'

  useEffect(() => {
    let active = true
    void bridge.getCredentialStatus().then(
      (value) => { if (active) setCredential(value) },
      () => { if (active) setCredential({ status: 'unavailable' }) },
    )
    void bridge.getEffectiveModels().then((value) => { if (active) setModels(value) }, () => undefined)
    return () => { active = false }
  }, [bridge])

  async function change(key: string | null) {
    setDraft('')
    setBusy(true)
    setFeedback(undefined)
    try {
      const response = key === null ? await bridge.clearGeminiKey() : await bridge.setGeminiKey(key)
      if ('code' in response) {
        setCredential(await bridge.getCredentialStatus())
        setFeedback(Object.hasOwn(copy, response.code) ? response.code as keyof typeof copy : 'CREDENTIAL_UNAVAILABLE')
      } else {
        setCredential(response)
        setFeedback(key === null ? 'removed' : 'saved')
      }
    } catch {
      setFeedback('CREDENTIAL_UNAVAILABLE')
    } finally {
      setBusy(false)
    }
  }

  async function runSetting(action: 'openConfigDirectory' | 'restartWorkspace', error: keyof typeof copy) {
    setBusy(true)
    setFeedback(undefined)
    try {
      if (!await bridge[action]()) setFeedback(error)
    } catch {
      setFeedback(error)
    } finally {
      setBusy(false)
    }
  }

  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!busy && draft.trim()) void change(draft.trim())
  }

  return (
    <Dialog open onOpenChange={open => { if (!open && !busy) void bridge.closeSettings() }}>
      <DialogContent
        className="top-0 left-0 h-full max-h-svh w-full max-w-none translate-x-0 translate-y-0 content-start gap-5 overflow-y-auto p-6 sm:max-w-none"
        closeLabel={label('close')}
        showCloseButton={!busy}
        onOpenAutoFocus={event => { event.preventDefault() }}
      >
        <DialogHeader>
          <DialogTitle>{label('title')}</DialogTitle>
          <DialogDescription>{label('pricing')}</DialogDescription>
        </DialogHeader>
        <form autoComplete="off" className="grid gap-2" onSubmit={save}>
          <label className="font-medium" htmlFor="desktop-gemini-key">{label('key')}</label>
          <Input aria-describedby={status ? 'desktop-gemini-key-status' : undefined} autoComplete="off"
            className={hasSavedKey ? 'placeholder:text-xs placeholder:text-foreground' : undefined}
            disabled={busy} id="desktop-gemini-key" maxLength={4096}
            placeholder={hasSavedKey ? '●'.repeat(credential.length) : undefined} type="password"
            spellCheck={false} value={draft} onChange={event => setDraft(event.currentTarget.value)} />
          {status && <p className={hasSavedKey ? 'sr-only' : 'text-sm text-muted-foreground'}
            id="desktop-gemini-key-status" role="status">{label(status)}</p>}
          <div className="flex flex-wrap gap-2">
            <Button disabled={busy || !draft.trim()} type="submit">{label('save')}</Button>
            <Button disabled={busy || !status || status === 'missing'} type="button" variant="outline" onClick={() => void change(null)}>{label('remove')}</Button>
          </div>
        </form>
        <section aria-labelledby="desktop-models-label" className="grid gap-2 border-t pt-4">
          <h2 className="font-medium" id="desktop-models-label">{label('models')}</h2>
          {models && <dl className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)] gap-x-4 gap-y-1">
            {([[label('text'), models.text], [label('voice'), models.voice], ...models.overrides]).map(([operation, model]) => (
              <div className="contents" key={operation}>
                <dt className="break-all text-muted-foreground">{operation}</dt>
                <dd className="break-all">{model}</dd>
              </div>
            ))}
          </dl>}
          <p className="text-muted-foreground">{label('configHelp')}</p>
          <div className="flex flex-wrap gap-2">
            <Button disabled={busy} variant="outline" onClick={() => void runSetting('openConfigDirectory', 'configFailed')}>{label('config')}</Button>
            <Button disabled={busy} variant="outline" onClick={() => void runSetting('restartWorkspace', 'restartCancelled')}>{label('restart')}</Button>
          </div>
        </section>
        {feedback && <p role="status">{label(feedback)}</p>}
      </DialogContent>
    </Dialog>
  )
}
