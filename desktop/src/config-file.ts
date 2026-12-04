import { lstat, open, writeFile } from 'node:fs/promises'

export async function prepareConfigurationFile(path: string, defaults: string): Promise<void> {
  const example = [
    '# The commented values below show the bundled defaults.',
    '# To override a value, uncomment its section and setting, then edit the value. Leave the other settings as comments.',
    '# コメント行は同梱の初期値です。変えたい設定とその見出しの # を外し、値を編集すると上書きされます。',
    '',
    ...defaults.trimEnd().split(/\r?\n/).map(line => line.startsWith('#') ? line : line ? '# ' + line : ''),
    '',
  ].join('\n')
  try {
    await writeFile(path, example, { flag: 'wx', mode: 0o600 })
    return
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error
  }
  const original = await lstat(path)
  if (!original.isFile() || original.size > 4) return
  const file = await open(path, 'a+')
  try {
    const current = await file.stat()
    if (current.dev !== original.dev || current.ino !== original.ino || current.size !== original.size) return
    const content = await file.readFile('utf8')
    if (!['{}', '{}\n', '{}\r\n'].includes(content)) return
    // A legacy empty mapping still inherits the defaults. Append only comments and never replace edits.
    await file.appendFile('\n# {} means there are no overrides. When adding settings, comment out that line as # {}.\n' +
      '# {} は上書き設定がない状態です。設定を書き加える場合は、その行を # {} にしてください。\n' + example, 'utf8')
  } finally {
    await file.close()
  }
}
