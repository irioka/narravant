import { useEffectEvent, useLayoutEffect, useRef, type KeyboardEvent, type RefObject } from 'react'
import { scrollTextRangeIntoView } from './script-scroll'

export type Selection = { start: number; end: number; direction?: HTMLTextAreaElement['selectionDirection'] }
type Edit = {
  offset: number
  removed: string
  inserted: string
  before: Selection
  after: Selection
}
type Action = 'undo' | 'redo'

export function selectionOf(input: HTMLTextAreaElement): Selection {
  return { start: input.selectionStart, end: input.selectionEnd, direction: input.selectionDirection }
}

// Store only the changed span. A replace-all is one span, even across many matches.
function difference(previous: string, next: string, before: Selection, after: Selection): Edit {
  const limit = Math.min(before.start, after.start, previous.length, next.length)
  // Most keystrokes change just the text between the old and new caret positions.
  if (previous.slice(0, limit) === next.slice(0, limit) && previous.slice(before.end) === next.slice(after.end)) {
    return { offset: limit, removed: previous.slice(limit, before.end), inserted: next.slice(limit, after.end), before, after }
  }
  let start = 0
  while (start < limit && previous[start] === next[start]) start++
  let left = previous.length
  let right = next.length
  while (left > start && right > start && previous[left - 1] === next[right - 1]) {
    left--
    right--
  }
  return { offset: start, removed: previous.slice(start, left), inserted: next.slice(start, right), before, after }
}

function historyFor(text: string) {
  return {
    text, undo: [] as Edit[], redo: [] as Edit[], size: 0,
    previousInput: '', time: 0, before: undefined as Selection | undefined,
    composition: undefined as { text: string; selection: Selection } | undefined,
    pending: undefined as Selection | undefined,
  }
}

function record(history: ReturnType<typeof historyFor>, next: string, before: Selection, after: Selection, type = '') {
  if (history.text === next) return
  const edit = difference(history.text, next, before, after)
  const last = history.undo.at(-1)
  const now = Date.now()
  const adjacent = last && type === history.previousInput && now - history.time < 1000
    && last.after.start === before.start && before.start === before.end
  if (adjacent && type === 'insertText' && !edit.removed && last.offset + last.inserted.length === edit.offset) {
    last.inserted += edit.inserted
    last.after = after
  } else if (adjacent && type === 'deleteContentBackward' && !edit.inserted && edit.offset + edit.removed.length === last.offset) {
    last.offset = edit.offset
    last.removed = edit.removed + last.removed
    last.after = after
  } else {
    history.undo.push(edit)
  }
  history.size += edit.removed.length + edit.inserted.length
  while (history.undo.length > 1 && (history.undo.length > 200 || history.size > 4_000_000)) {
    const oldest = history.undo.shift()!
    history.size -= oldest.removed.length + oldest.inserted.length
  }
  history.redo.length = 0
  history.previousInput = type
  history.time = now
  history.text = next
}

export function useScriptHistory(
  editor: RefObject<HTMLTextAreaElement | null>, value: string, editable: boolean,
  onChange: (text: string) => void, onPosition: (text: string, offset: number) => void,
) {
  const state = useRef(historyFor(value))
  const available = () => ({
    undo: editable && state.current.undo.length > 0,
    redo: editable && state.current.redo.length > 0,
  })
  const sent = useRef<ReturnType<typeof available> | null>(null)
  const syncMenu = () => {
    if (!window.narravantDesktop?.setScriptHistory || document.activeElement !== editor.current) return
    const next = available()
    if (sent.current?.undo === next.undo && sent.current.redo === next.redo) return
    sent.current = next
    window.narravantDesktop.setScriptHistory(next)
  }
  const blur = () => {
    state.current.previousInput = ''
    if (sent.current) window.narravantDesktop?.setScriptHistory?.(null)
    sent.current = null
  }

  function apply(text: string, selection: Selection) {
    state.current.pending = selection
    onChange(text)
    onPosition(text, selection.start)
  }

  function replace(text: string, after: Selection) {
    const input = editor.current
    if (!editable || !input || state.current.composition) return
    const before = selectionOf(input)
    input.focus({ preventScroll: true })
    if (text === value) {
      input.setSelectionRange(after.start, after.end)
      onPosition(text, after.start)
      return
    }
    record(state.current, text, before, after)
    apply(text, after)
  }

  function run(action: Action) {
    const history = state.current
    if (!editable || history.composition) return
    const edit = history[action].pop()
    if (!edit) return
    const undo = action === 'undo'
    history[undo ? 'redo' : 'undo'].push(edit)
    history.size += (undo ? -1 : 1) * (edit.removed.length + edit.inserted.length)
    history.previousInput = ''
    history.before = undefined
    history.text = history.text.slice(0, edit.offset) + (undo ? edit.removed : edit.inserted)
      + history.text.slice(edit.offset + (undo ? edit.inserted : edit.removed).length)
    apply(history.text, undo ? edit.before : edit.after)
  }

  useLayoutEffect(() => {
    const input = editor.current
    if (!input) return
    if (state.current.text !== value) state.current = historyFor(value)
    const range = state.current.pending
    if (range) {
      state.current.pending = undefined
      input.setSelectionRange(range.start, range.end, range.direction)
      scrollTextRangeIntoView(input, value, range)
    }
    syncMenu()
  })

  const onHistoryAction = useEffectEvent(run)
  useLayoutEffect(() => {
    const input = editor.current
    if (!input) return
    // Native beforeinput includes paste, deletion and browser history gestures.
    const beforeInput = (event: InputEvent) => {
      if (event.isComposing || state.current.composition) return
      if (event.inputType === 'historyUndo' || event.inputType === 'historyRedo') {
        event.preventDefault()
        onHistoryAction(event.inputType === 'historyUndo' ? 'undo' : 'redo')
      } else {
        state.current.before = selectionOf(input)
      }
    }
    input.addEventListener('beforeinput', beforeInput)
    const unsubscribe = window.narravantDesktop?.onMenuAction?.(action => {
      if (document.activeElement === input && (action === 'undo' || action === 'redo')) onHistoryAction(action)
    })
    return () => {
      input.removeEventListener('beforeinput', beforeInput)
      unsubscribe?.()
      if (sent.current) window.narravantDesktop?.setScriptHistory?.(null)
      sent.current = null
    }
  }, [editor])

  function inputChanged(input: HTMLTextAreaElement, type: string) {
    if (!editable) return
    const history = state.current
    const after = selectionOf(input)
    if (history.composition) history.text = input.value
    else record(history, input.value, history.before ?? { start: value.length, end: value.length }, after, type)
    history.before = undefined
    onChange(input.value)
    onPosition(input.value, after.start)
  }

  function keyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.nativeEvent.isComposing || state.current.composition || event.altKey) return
    const key = event.key.toLowerCase()
    if ((event.metaKey || event.ctrlKey) && (key === 'z' || (key === 'y' && event.ctrlKey && !event.shiftKey))) {
      event.preventDefault()
      run(key === 'y' || event.shiftKey ? 'redo' : 'undo')
    }
  }

  return {
    available, replace, run, inputChanged, keyDown, syncMenu, blur,
    compositionStart(input: HTMLTextAreaElement) {
      state.current.composition = { text: value, selection: selectionOf(input) }
    },
    compositionEnd(input: HTMLTextAreaElement) {
      const history = state.current
      const original = history.composition
      history.composition = undefined
      if (!original) return
      history.text = original.text
      record(history, input.value, original.selection, selectionOf(input))
      syncMenu()
    },
  }
}
