import { ContextMenu } from 'radix-ui'
import { useState, type ReactElement, type RefObject } from 'react'
import { toast } from 'sonner'
import { useLocale } from '@/i18n/LocaleProvider'
import { selectionOf, type useScriptHistory } from './use-script-history'

interface Props {
  children: ReactElement
  editor: RefObject<HTMLTextAreaElement | null>
  history: ReturnType<typeof useScriptHistory>
  editable: boolean
}

export function ScriptContextMenu({ children, editor, history, editable }: Props) {
  const ja = useLocale().locale === 'ja'
  const [options, setOptions] = useState({ undo: false, redo: false, selected: false })
  // Electron uses native clipboard roles, without granting renderer clipboard access.
  if (window.narravantDesktop) return children

  const mac = /Mac|iPhone|iPad/.test(navigator.platform)
  const modifier = mac ? '⌘' : 'Ctrl+'
  const clipboard = async (action: 'cut' | 'copy' | 'paste') => {
    const input = editor.current
    if (!input) return
    const { start, end } = selectionOf(input)
    const source = input.value
    let text = ''
    try {
      if (action === 'paste') {
        text = (await navigator.clipboard.readText()).replace(/\r\n?/g, '\n')
        if (!text) return
      } else {
        await navigator.clipboard.writeText(source.slice(start, end))
        if (action === 'copy') return
      }
    } catch {
      const shortcut = modifier + { cut: 'X', copy: 'C', paste: 'V' }[action]
      toast.error(ja ? 'クリップボードにアクセスできません。' + shortcut + ' を使ってください。'
        : 'Clipboard access unavailable. Use ' + shortcut + '.')
      return
    }
    // A browser permission prompt can outlive the selection or document.
    if (input !== editor.current || input.readOnly || input.value !== source
      || input.selectionStart !== start || input.selectionEnd !== end) return
    const caret = start + text.length
    history.replace(source.slice(0, start) + text + source.slice(end), { start: caret, end: caret })
  }
  const item = (label: string, key: string, enabled: boolean, select: () => void) =>
    <ContextMenu.Item disabled={!enabled} onSelect={select}
      className="flex cursor-default items-center justify-between gap-6 rounded-md px-2 py-1.5 text-sm outline-none data-disabled:opacity-50 data-highlighted:bg-accent">
      {label}<span aria-hidden className="text-xs text-muted-foreground">{modifier}{key}</span>
    </ContextMenu.Item>

  return <ContextMenu.Root modal={false} onOpenChange={open => {
    const input = editor.current
    if (open && input) setOptions({ ...history.available(), selected: input.selectionStart !== input.selectionEnd })
  }}>
    <ContextMenu.Trigger asChild disabled={!editable}>{children}</ContextMenu.Trigger>
    <ContextMenu.Portal>
      <ContextMenu.Content className="z-50 min-w-48 rounded-lg bg-popover p-1 text-popover-foreground shadow-md ring-1 ring-foreground/10"
        onCloseAutoFocus={event => {
          event.preventDefault()
          editor.current?.focus({ preventScroll: true })
        }}>
        {item(ja ? '元に戻す' : 'Undo', 'Z', options.undo, () => history.run('undo'))}
        {item(ja ? 'やり直す' : 'Redo', mac ? '⇧Z' : 'Shift+Z', options.redo, () => history.run('redo'))}
        <ContextMenu.Separator className="my-1 h-px bg-border" />
        {item(ja ? '切り取り' : 'Cut', 'X', options.selected && editable, () => void clipboard('cut'))}
        {item(ja ? 'コピー' : 'Copy', 'C', options.selected, () => void clipboard('copy'))}
        {item(ja ? '貼り付け' : 'Paste', 'V', editable, () => void clipboard('paste'))}
        <ContextMenu.Separator className="my-1 h-px bg-border" />
        {item(ja ? 'すべて選択' : 'Select All', 'A', true, () => editor.current?.select())}
      </ContextMenu.Content>
    </ContextMenu.Portal>
  </ContextMenu.Root>
}
