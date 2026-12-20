import { ChevronDown, ChevronUp, X } from 'lucide-react'
import { useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useLocale } from '@/i18n/LocaleProvider'
import { scrollTextRangeIntoView } from './script-scroll'

function matches(text: string, query: string) {
  const result: number[] = []
  if (!query) return result
  for (let i = text.indexOf(query); i !== -1; i = text.indexOf(query, i + query.length)) result.push(i)
  return result
}

// A textarea loses its selection color when a search control has focus.
function highlightMatches(editor: HTMLTextAreaElement, text: string, offsets: number[], current: number, length: number) {
  const layer = document.createElement('div')
  layer.setAttribute('aria-hidden', 'true')
  layer.className = 'pointer-events-none absolute inset-y-0 left-0 overflow-hidden whitespace-pre-wrap p-7 font-mono text-sm leading-7 text-transparent select-none'
  layer.style.overflowWrap = 'break-word'
  // Bound the number of nodes even for single-character queries in a long book.
  const first = Math.max(0, current - 500)
  const end = Math.min(offsets.length, current + 501)
  let cursor = 0
  for (let i = first; i < end; i++) {
    const start = offsets[i]
    const mark = document.createElement('mark')
    mark.className = i === current ? 'bg-amber-400/60 text-transparent' : 'bg-amber-300/25 text-transparent'
    mark.textContent = text.slice(start, start + length)
    layer.append(text.slice(cursor, start), mark)
    cursor = start + length
  }
  layer.append(text.slice(cursor) + '\u200b')
  editor.after(layer)
  const scroll = () => { layer.scrollTop = editor.scrollTop }
  const resize = () => {
    layer.style.width = editor.clientWidth + 'px'
    scroll()
  }
  const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(resize) : undefined
  observer?.observe(editor)
  editor.addEventListener('scroll', scroll)
  resize()
  return () => {
    editor.removeEventListener('scroll', scroll)
    observer?.disconnect()
    layer.remove()
  }
}

interface Props {
  editor: RefObject<HTMLTextAreaElement | null>
  value: string
  editable: boolean
  onReplace: (text: string, selection: { start: number; end: number }) => void
  onPosition: (text: string, offset: number) => void
  onClose: () => void
}

export function ScriptSearch({ editor, value, editable, onReplace, onPosition, onClose }: Props) {
  const { locale } = useLocale()
  const ja = locale === 'ja'
  const [query, setQuery] = useState('')
  const [replacement, setReplacement] = useState('')
  const [index, setIndex] = useState(0)
  const offsets = useMemo(() => matches(value, query), [value, query])
  const current = Math.min(index, offsets.length - 1)
  const offset = offsets[current]
  useLayoutEffect(() => {
    if (editor.current && current >= 0) return highlightMatches(editor.current, value, offsets, current, query.length)
  }, [editor, value, offsets, current, query.length])
  useLayoutEffect(() => {
    const input = editor.current
    if (!input || !query) return
    const followSelection = () => {
      if (document.activeElement !== input || input.selectionEnd - input.selectionStart !== query.length) return
      const match = offsets.indexOf(input.selectionStart)
      if (match >= 0) setIndex(match)
    }
    input.addEventListener('select', followSelection)
    return () => input.removeEventListener('select', followSelection)
  }, [editor, offsets, query])
  const pending = useRef<{ value: string; start: number; end: number } | null>(null)
  const select = (source: string, start: number, length: number) => {
    pending.current = { value: source, start, end: start + length }
    onPosition(source, start)
  }
  useLayoutEffect(() => {
    const range = pending.current
    const element = editor.current
    if (!range || !element || value !== range.value) return
    pending.current = null
    element.setSelectionRange(range.start, range.end)
    scrollTextRangeIntoView(element, value, range)
  })
  const find = (text: string) => {
    setQuery(text)
    setIndex(0)
    const first = value.indexOf(text)
    if (text && first >= 0) select(value, first, text.length)
    else if (editor.current) editor.current.setSelectionRange(editor.current.selectionStart, editor.current.selectionStart)
  }
  const navigate = (delta: number, focusEditor = false) => {
    if (!offsets.length) return
    if (focusEditor) editor.current?.focus({ preventScroll: true })
    const next = (current + delta + offsets.length) % offsets.length
    setIndex(next)
    select(value, offsets[next], query.length)
  }
  const replace = (all: boolean) => {
    if (!editable || offset === undefined) return
    const text = all ? value.split(query).join(replacement)
      : value.slice(0, offset) + replacement + value.slice(offset + query.length)
    const remaining = matches(text, query)
    const next = all ? 0 : Math.max(0, remaining.findIndex(start => start >= offset + replacement.length))
    setIndex(next)
    const start = remaining[next] ?? (all ? offsets[0] : offset)
    onReplace(text, { start, end: start + (remaining.length ? query.length : replacement.length) })
  }
  const findLabel = ja ? '検索文字列' : 'Find'
  const replaceLabel = ja ? '置換文字列' : 'Replace with'
  return <div className="grid gap-1.5 border-b bg-card p-2" role="search" onKeyDown={event => {
    if (event.nativeEvent.isComposing) return
    if (event.key === 'Escape') { event.preventDefault(); onClose() }
  }}>
    <div className="flex items-center gap-1">
      <Input autoFocus aria-label={findLabel} placeholder={findLabel} value={query} onChange={event => find(event.target.value)}
        onKeyDown={event => {
          if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
            event.preventDefault()
            navigate(event.shiftKey ? -1 : 1)
          }
        }} />
      <span className="shrink-0 px-1 text-xs tabular-nums" role="status">
        {query && !offsets.length ? (ja ? '該当なし' : 'No matches') : `${current + 1} / ${offsets.length}`}
      </span>
      <Button aria-label={ja ? '前の一致' : 'Previous match'} disabled={!offsets.length} onClick={() => navigate(-1, true)} size="icon" variant="ghost"><ChevronUp /></Button>
      <Button aria-label={ja ? '次の一致' : 'Next match'} disabled={!offsets.length} onClick={() => navigate(1, true)} size="icon" variant="ghost"><ChevronDown /></Button>
      <Button aria-label={ja ? '検索を閉じる' : 'Close search'} onClick={onClose} size="icon" variant="ghost"><X /></Button>
    </div>
    <div className="flex gap-1">
      <Input aria-label={replaceLabel} placeholder={replaceLabel} value={replacement} onChange={event => setReplacement(event.target.value)} />
      <Button size="sm" variant="outline" disabled={!editable || !offsets.length} onClick={() => replace(false)}>{ja ? '置換' : 'Replace'}</Button>
      <Button size="sm" variant="outline" disabled={!editable || !offsets.length} onClick={() => replace(true)}>{ja ? 'すべて置換' : 'Replace all'}</Button>
    </div>

  </div>
}
