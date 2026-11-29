import { fireEvent, screen, waitFor } from '@testing-library/react'

export const testImportOptions = {
  default_max_duration_minutes: 150,
  min_duration_minutes: 1,
  max_duration_minutes: 1440,
  max_instructions_characters: 4000,
  max_source_characters: 1_000_000,
  max_upload_bytes: 52_428_800,
}

export async function startImportFromDialog(file: File) {
  fireEvent.click(screen.getByRole('button', { name: /^(文書の取り込み|Import document)$/ }))
  const input = await screen.findByLabelText(/^(原稿ファイル|Source file)$/)
  fireEvent.change(input, { target: { files: [file] } })
  const start = screen.getByRole('button', { name: /^(取り込みを開始|Start import)$/ })
  await waitFor(() => expectEnabled(start))
  fireEvent.click(start)
}

function expectEnabled(button: HTMLElement) {
  if ((button as HTMLButtonElement).disabled) throw new Error('Import conditions are still loading.')
}

export const durationAssumptions = {
  ja_characters_per_minute: 350, en_words_per_minute: 160,
  scene_pause_ms: 3000, speaker_change_pause_ms: 1000, narrator_sentence_pause_ms: 1000,
  short_pause_ms: 300, long_pause_ms: 1000,
}
