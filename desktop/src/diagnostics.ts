import type { Stats } from 'node:fs'
import { constants } from 'node:fs'
import { lstat, mkdir, open, readFile, rename, unlink, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'

const levels = { DEBUG: 10, INFO: 20, WARN: 30, ERROR: 40 } as const
type Level = keyof typeof levels
type LoggingSettings = { maxFileBytes: number; fileCount: number; retentionDays: number; level: Level }
type Lifecycle = 'app_started' | 'app_stopped' | 'workspace_starting' | 'workspace_ready' | 'workspace_exited' |
  'workspace_stop_failed' | 'renderer_exited' | 'detailed_logging_enabled' | 'detailed_logging_disabled'

const startupCodes = new Set([
  'VERSION_MISMATCH', 'WORKSPACE_BUSY', 'BIND_FAILED', 'STARTUP_FAILED', 'INVALID_LAUNCH', 'CONFIG_INVALID',
  'WORKSPACE_INVALID', 'WORKSPACE_INCOMPATIBLE', 'LIBRARY_INVALID', 'LIBRARY_UNSUPPORTED', 'SOURCE_CHANGED',
  'NO_SPACE', 'SIDECAR_UNAVAILABLE', 'SIDECAR_EXITED', 'STARTUP_TIMEOUT', 'PROTOCOL_ERROR', 'HEALTH_CHECK_FAILED',
  'SIDECAR_STOP_FAILED',
])
const areas = new Set(['documents', 'tasks', 'voices', 'pronunciation-dictionaries', 'emotion-arc', 'playback'])
const taskFailureCodes = new Set([
  'IMPORT_FAILED', 'GEMINI_KEY_REQUIRED', 'GEMINI_KEY_INVALID', 'GEMINI_UNREACHABLE', 'CONFLICT',
  'ADAPTATION_VERIFICATION_FAILED', 'SOURCE_CLASSIFICATION_INCONCLUSIVE', 'INVALID_SCRIPT_STRUCTURE',
  'INVALID_NATIVE_DOCUMENT', 'INVALID_ENCODING', 'MALFORMED_PDF', 'MALFORMED_FDX', 'VALIDATION_ERROR',
  'FILE_TOO_LARGE', 'EMPTY_FILE', 'UNSUPPORTED_MEDIA_TYPE',
])
type LogFields = Record<string, string | number | boolean>
const maxFiles = 8
const noFollow = constants.O_NOFOLLOW ?? 0

function missing(error: unknown): boolean {
  return (error as NodeJS.ErrnoException | undefined)?.code === 'ENOENT'
}

async function regularFile(path: string): Promise<Stats | undefined> {
  try {
    const info = await lstat(path)
    if (!info.isFile() || info.nlink !== 1) throw new Error('Unsafe diagnostics file')
    return info
  } catch (error) {
    if (!missing(error)) throw error
  }
}

function decodeSettings(text: string): LoggingSettings | undefined {
  try {
    const value = JSON.parse(text.replace(/^\uFEFF/, '')) as LoggingSettings | null
    const within = (number: number, min: number, max: number) => Number.isSafeInteger(number) && number >= min && number <= max
    if (value && within(value.maxFileBytes, 16_384, 10 * 1024 * 1024) && within(value.fileCount, 1, maxFiles) &&
        within(value.retentionDays, 1, 90) && typeof value.level === 'string' && Object.hasOwn(levels, value.level)) return value
  } catch { /* The user's file is retained when it cannot be parsed. */ }
}

async function readUserSettings(path: string): Promise<LoggingSettings | undefined> {
  const file = await open(path, constants.O_RDONLY | noFollow)
  try {
    const [actual, expected] = await Promise.all([file.stat(), regularFile(path)])
    if (!expected || actual.dev !== expected.dev || actual.ino !== expected.ino || actual.size > 4096) return
    const buffer = Buffer.alloc(4097)
    const { bytesRead } = await file.read(buffer)
    if (bytesRead <= 4096) return decodeSettings(buffer.toString('utf8', 0, bytesRead))
  } finally { await file.close() }
}

export class Diagnostics {
  readonly directory: string
  private readonly files: string[]
  private settings?: Promise<LoggingSettings>
  private configuredLevel?: Level
  private sessionDetailed = false
  private queue = Promise.resolve()
  private pending = 0

  constructor(private readonly profile: string, private readonly version: string, private readonly mirror: boolean,
    private readonly defaultsFile: string) {
    this.directory = join(profile, 'logs')
    const base = join(this.directory, 'narravant.log')
    this.files = Array.from({ length: maxFiles }, (_, index) => index ? `${base}.${index}` : base)
  }

  get detailedConfigured(): boolean {
    return this.configuredLevel === 'DEBUG'
  }

  get detailed(): boolean {
    return this.detailedConfigured || this.sessionDetailed
  }

  setDetailed(enabled: boolean): void {
    if (this.detailedConfigured) return
    this.sessionDetailed = enabled
    this.lifecycle(enabled ? 'detailed_logging_enabled' : 'detailed_logging_disabled')
  }

  lifecycle(event: Lifecycle): void {
    const level = event === 'workspace_starting' ? 'DEBUG' :
      event === 'workspace_exited' || event === 'workspace_stop_failed' || event === 'renderer_exited' ? 'ERROR' : 'INFO'
    this.record(level, event)
  }

  startupFailure(error: unknown): string {
    const code = error instanceof Error && startupCodes.has(error.message) ? error.message : 'STARTUP_FAILED'
    this.record('ERROR', 'workspace_start_failed', { code })
    return code
  }

  request(url: string, status?: number): void {
    const path = URL.parse(url)?.pathname
    if (!path) return
    const area = path.split('/')[3]
    if (!path.startsWith('/api/v1/') || !area || !areas.has(area)) return
    const validStatus = typeof status === 'number' && Number.isInteger(status) && status >= 100 && status <= 599
    if (validStatus) this.record(status >= 500 ? 'WARN' : 'DEBUG', 'local_request', { area, status })
    else this.record('DEBUG', 'local_request_failed', { area })
  }

  taskFailure(frame: Record<string, unknown>): void {
    const { operation, code, retryable, providerStatus } = frame
    if (operation !== 'document_import' && operation !== 'document_shortening') return
    const fields: LogFields = {
      operation, code: typeof code === 'string' && taskFailureCodes.has(code) ? code : 'UNKNOWN_TASK_FAILURE',
    }
    if (typeof retryable === 'boolean') fields.retryable = retryable
    if (typeof providerStatus === 'number' && Number.isInteger(providerStatus) && providerStatus >= 100 && providerStatus <= 599) {
      fields.providerStatus = providerStatus
    }
    this.record('ERROR', 'task_failed', fields)
  }

  async openDirectory(): Promise<string | null> {
    await this.flush()
    try {
      await this.assertDirectory()
      return this.directory
    } catch { return null }
  }

  flush(timeoutMs?: number): Promise<void> {
    return timeoutMs === undefined ? this.queue : Promise.race([this.queue, delay(timeoutMs, undefined, { ref: false })])
  }

  private record(level: Level, event: string, fields: LogFields = {}): void {
    if (this.pending >= 256 || (level === 'DEBUG' && this.configuredLevel !== undefined && !this.detailed)) return
    const sessionDetailed = this.sessionDetailed
    const line = this.format(level, event, fields)
    this.pending++
    this.queue = this.queue.then(async () => {
      this.settings ??= this.initialize().catch(error => { this.settings = undefined; throw error })
      const settings = await this.settings
      if (!sessionDetailed && levels[level] < levels[settings.level]) return
      if (this.mirror) process.stderr.write(line)
      await this.append(line, settings)
    }).catch(() => { /* Unavailable diagnostics must never prevent the app from operating. */ })
      .finally(() => { this.pending-- })
  }

  private format(level: Level, event: string, fields: LogFields = {}): string {
    return JSON.stringify({ time: new Date().toISOString(), level, event, version: this.version,
      platform: process.platform, arch: process.arch, ...fields }) + '\n'
  }

  private async assertDirectory(): Promise<void> {
    if (!(await lstat(this.profile)).isDirectory() || !(await lstat(this.directory)).isDirectory()) {
      throw new Error('Unsafe diagnostics directory')
    }
  }

  private async initialize(): Promise<LoggingSettings> {
    if (!(await lstat(this.profile)).isDirectory()) throw new Error('Unsafe profile directory')
    await mkdir(this.directory, { mode: 0o700 }).catch(error => {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error
    })
    await this.assertDirectory()
    const defaults = await readFile(this.defaultsFile, 'utf8')
    const initial = decodeSettings(defaults)
    if (!initial) throw new Error('Invalid bundled logging settings')
    const configPath = join(this.directory, 'logging.json')
    await writeFile(configPath, defaults, { flag: 'wx', mode: 0o600 }).catch(error => {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error
    })
    const configured = await readUserSettings(configPath)
    const settings = configured ?? initial
    const oldest = Date.now() - settings.retentionDays * 24 * 60 * 60 * 1000
    for (const [index, file] of this.files.entries()) {
      const stored = await regularFile(file)
      if (stored && (index >= settings.fileCount || stored.mtimeMs < oldest || stored.size > settings.maxFileBytes)) await unlink(file)
    }
    if (!configured) {
      const line = this.format('WARN', 'logging_configuration_invalid')
      if (this.mirror) process.stderr.write(line)
      await this.append(line, settings)
    }
    this.configuredLevel = settings.level
    return settings
  }

  private async append(line: string, settings: LoggingSettings): Promise<void> {
    await this.assertDirectory()
    const current = this.files[0]!
    const existing = await regularFile(current)
    if (existing && existing.size + Buffer.byteLength(line) > settings.maxFileBytes) {
      const last = settings.fileCount - 1
      if (await regularFile(this.files[last]!)) await unlink(this.files[last]!)
      for (let age = last - 1; age >= 0; age--) {
        if (await regularFile(this.files[age]!)) await rename(this.files[age]!, this.files[age + 1]!)
      }
    }
    const file = await open(current, constants.O_CREAT | constants.O_WRONLY | constants.O_APPEND | noFollow, 0o600)
    try {
      const [actual, expected] = await Promise.all([file.stat(), regularFile(current)])
      if (!expected || actual.dev !== expected.dev || actual.ino !== expected.ino || actual.nlink !== 1) return
      await this.assertDirectory()
      await file.appendFile(line)
    } finally { await file.close() }
  }
}
