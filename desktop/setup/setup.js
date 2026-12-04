const japanese = navigator.language.startsWith('ja')
document.documentElement.lang = japanese ? 'ja' : 'en'
const status = document.getElementById('status')
const retry = document.getElementById('retry')
const repair = document.getElementById('repair')
const logs = document.getElementById('logs')
const bridge = window.narravantSetup
const messages = {
  STARTING: ['Opening your library…', '作品を開いています…'],
  WORKSPACE_BUSY: ['The workspace is in use. Close the other session and retry.', '作業領域は使用中です。ほかのセッションを閉じて再試行してください。'],
  VERSION_MISMATCH: ['The app and its backend versions differ.', 'アプリと同梱バックエンドの版が一致しません。'],
  SIDECAR_UNAVAILABLE: ['The bundled backend could not be opened.', '同梱バックエンドを開けませんでした。'],
  SIDECAR_EXITED: ['The local backend stopped.', 'ローカルのバックエンドが停止しました。'],
  STARTUP_TIMEOUT: ['The local backend did not finish starting in time.', 'ローカルのバックエンドの起動が時間内に完了しませんでした。'],
  BIND_FAILED: ['The local backend could not open a loopback port.', 'ローカルのバックエンドがループバックポートを開けませんでした。'],
  PROTOCOL_ERROR: ['The app and its backend could not communicate.', 'アプリと同梱バックエンドの間で通信できませんでした。'],
  HEALTH_CHECK_FAILED: ['The local backend did not respond correctly.', 'ローカルのバックエンドから正常な応答がありませんでした。'],
  SIDECAR_STOP_FAILED: ['The local backend has not stopped yet.', 'ローカルのバックエンドがまだ停止していません。'],
  STARTUP_FAILED: ['The local workspace could not start.', 'ローカルの作業領域を起動できませんでした。'],
  CONFIG_INVALID: ['Check config.yaml and retry. Your configuration file was kept.', 'config.yaml を確認して再試行してください。設定ファイルは保持されています。'],
  WORKSPACE_INVALID: ['The library could not be read.', '作品データを読み込めませんでした。'],
  WORKSPACE_INCOMPATIBLE: ['This app version cannot open the current workspace. Open it with a compatible version.', '現在の作業領域はこのアプリ版では開けません。対応する版で開いてください。'],
  NO_SPACE: ['There is not enough free disk space to complete the operation.', '処理に必要な空き容量が足りません。'],
}

function show(code, issue) {
  const message = Object.hasOwn(messages, code) ? messages[code] : messages.STARTUP_FAILED
  const position = [
    Number.isInteger(issue?.line) ? `${japanese ? '行' : 'Line'} ${issue.line}` : '',
    Number.isInteger(issue?.column) ? `${japanese ? '列' : 'Column'} ${issue.column}` : '',
    typeof issue?.setting === 'string' ? issue.setting : '',
  ].filter(Boolean).join(' · ')
  status.textContent = [message[japanese ? 1 : 0], position].filter(Boolean).join(' ')
  retry.hidden = code === 'STARTING'
  repair.hidden = code !== 'CONFIG_INVALID'
  logs.hidden = code === 'STARTING'
}

retry.textContent = japanese ? '再試行' : 'Retry'
repair.textContent = japanese ? '設定フォルダーを開く' : 'Open configuration folder'
logs.textContent = japanese ? 'ログフォルダーを開く' : 'Open log folder'
show('STARTING')
bridge.onStatus(show)
retry.addEventListener('click', async () => {
  retry.disabled = true
  try { await bridge.retry() } finally { retry.disabled = false }
})
repair.addEventListener('click', async () => {
  if (!await bridge.openConfigDirectory()) status.textContent = japanese
    ? '設定フォルダーを開けませんでした。' : 'Could not open the configuration folder.'
})
logs.addEventListener('click', async () => {
  if (!await bridge.openLogDirectory()) status.textContent = japanese
    ? 'ログフォルダーを開けませんでした。' : 'Could not open the log folder.'
})
