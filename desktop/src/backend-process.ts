import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process'
import { randomBytes, randomUUID } from 'node:crypto'
import { get } from 'node:http'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'

import { sessionHeader } from './boundary'
import type { CredentialCommand, CredentialState, CredentialTransport } from './credential-store'

const maxFrame = 64 * 1024
const protocolVersion = 1
const failureCodes = new Set([
  'VERSION_MISMATCH', 'WORKSPACE_BUSY', 'BIND_FAILED', 'STARTUP_FAILED', 'INVALID_LAUNCH', 'CONFIG_INVALID',
  'WORKSPACE_INVALID', 'WORKSPACE_INCOMPATIBLE', 'LIBRARY_INVALID', 'LIBRARY_UNSUPPORTED',
  'SOURCE_CHANGED', 'NO_SPACE',
])
const maintenanceFailureCodes = new Set([
  'WORKSPACE_BUSY', 'WORKSPACE_INVALID', 'WORKSPACE_INCOMPATIBLE', 'NO_PREVIOUS', 'SOURCE_CHANGED',
  'CONFIG_INVALID', 'LIBRARY_INVALID', 'LIBRARY_UNSUPPORTED', 'BACKUP_INVALID', 'NO_SPACE',
  'PATH_INVALID', 'WORKSPACE_FAILED', 'PROTOCOL_ERROR', 'VERSION_MISMATCH',
])

export interface ConfigurationIssue {
  line?: number
  column?: number
  setting?: string
}

export interface BackendOptions {
  command: string
  args: string[]
  appVersion: string
  workspaceRoot: string
  assetsDir: string
  configDir: string
  geminiKey?: string
  startupTimeoutMs?: number
  onTaskFailure?: (frame: Record<string, unknown>) => void
}

export type PrepareWorkspace =
  | { operation: 'prepare'; source: 'web_state'; sourcePath: string; configPath?: string }
  | { operation: 'prepare'; source: 'backup_archive'; sourcePath: string }
  | { operation: 'prepare'; source: 'previous' }

type MaintenanceCommand =
  | { operation: 'activate'; stateId: string; expectedCurrent: string | null }
  | { operation: 'discard'; stateId: string }
  | { operation: 'backup'; destinationPath: string }

export type PreparedWorkspace = {
  ok: true
  stateId: string
  expectedCurrent: string | null
  documents: number
  versions: number
  voices: number
  databaseVersion: number
  stateBytes?: number
  previousBytes?: number
}
type MaintenanceFailure = { ok: false; code: string }
type MaintenanceSuccess = { ok: true; previousBytes?: number }

export function isStateId(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{32}$/.test(value)
}

function spawnBackend(options: BackendOptions): ChildProcessWithoutNullStreams {
  const env: NodeJS.ProcessEnv = { PYTHONNOUSERSITE: '1', PYTHONUTF8: '1' }
  for (const key of ['SystemRoot', 'WINDIR', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
    'TMP', 'TEMP', 'TMPDIR', 'HOME', 'LANG', 'LC_ALL', 'TZ']) {
    if (process.env[key]) env[key] = process.env[key]
  }
  const child = spawn(options.command, options.args, {
    env, shell: false, windowsHide: true, detached: process.platform !== 'win32',
    stdio: ['pipe', 'pipe', 'pipe'],
  })
  child.stderr.resume()
  return child
}

async function forceStop(child: ChildProcessWithoutNullStreams): Promise<void> {
  const pid = child.pid
  if (!pid || child.exitCode !== null || child.signalCode !== null) return
  if (process.platform === 'win32') {
    const taskkill = join(process.env.SystemRoot ?? 'C:\\Windows', 'System32', 'taskkill.exe')
    await new Promise<void>(resolve => {
      const killer = spawn(taskkill, ['/pid', String(pid), '/t', '/f'], { stdio: 'ignore', windowsHide: true })
      killer.once('error', () => resolve())
      killer.once('close', () => resolve())
    })
  } else {
    try { process.kill(-pid, 'SIGKILL') } catch { /* The process group may already be gone. */ }
  }
  if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL')
}

function decodeMaintenance(response: Buffer, request: PrepareWorkspace | MaintenanceCommand, exitCode: number | null):
    PreparedWorkspace | MaintenanceSuccess | MaintenanceFailure {
  const protocolError = () => new Error('PROTOCOL_ERROR')
  if (response.length === 0 || response.indexOf(10) !== response.length - 1) throw protocolError()
  const frame: unknown = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(response.subarray(0, -1)))
  if (!frame || typeof frame !== 'object') throw protocolError()
  const { type, operation, ok, code, stateId, expectedCurrent, documents, versions, voices, databaseVersion,
    stateBytes, previousBytes } = frame as Record<string, unknown>
  if (type !== 'maintenance_result' || operation !== request.operation) throw protocolError()
  if (ok === false && exitCode === 1 && typeof code === 'string' && maintenanceFailureCodes.has(code)) {
    return { ok: false, code }
  }
  if (ok !== true || exitCode !== 0) throw protocolError()
  const count = (value: unknown): value is number =>
    typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
  if (previousBytes != null && !count(previousBytes)) throw protocolError()
  const previous = previousBytes == null ? {} : { previousBytes }
  if (request.operation === 'activate') {
    if (stateId !== request.stateId) throw protocolError()
    return { ok: true, ...previous }
  }
  if (request.operation === 'prepare') {
    if (!isStateId(stateId) || (expectedCurrent !== null && !isStateId(expectedCurrent)) ||
      stateId === expectedCurrent || !count(documents) || !count(versions) || !count(voices) ||
      !count(databaseVersion) || databaseVersion === 0 || (stateBytes != null && !count(stateBytes))) {
      throw protocolError()
    }
    return {
      ok: true, stateId, expectedCurrent, documents, versions, voices, databaseVersion, ...previous,
      ...(stateBytes == null ? {} : { stateBytes }),
    }
  }
  return { ok: true }
}

export function runMaintenance(options: BackendOptions, request: PrepareWorkspace):
  Promise<PreparedWorkspace | MaintenanceFailure>
export function runMaintenance(options: BackendOptions, request: MaintenanceCommand):
  Promise<MaintenanceSuccess | MaintenanceFailure>
export function runMaintenance(options: BackendOptions, request: PrepareWorkspace | MaintenanceCommand):
  Promise<PreparedWorkspace | MaintenanceSuccess | MaintenanceFailure> {
  const { workspaceRoot, configDir, appVersion } = options
  const input = JSON.stringify({
    type: 'maintenance', protocolVersion, hostPid: process.pid, workspaceRoot, configDir, appVersion, ...request,
  })
  if (Buffer.byteLength(input) > maxFrame) return Promise.reject(new Error('PROTOCOL_ERROR'))
  return new Promise((resolve, reject) => {
    const child = spawnBackend(options)
    let output = Buffer.alloc(0)
    let failure: string | undefined
    let waitForExit: ReturnType<typeof setTimeout> | undefined
    const terminate = (code: string) => {
      if (failure) return
      failure = code
      void forceStop(child)
      waitForExit = setTimeout(() => reject(new Error('SIDECAR_STOP_FAILED')), 3_000)
    }
    const timeout = setTimeout(() => terminate('MAINTENANCE_TIMEOUT'), 10 * 60_000)
    child.once('error', () => { failure ??= 'SIDECAR_UNAVAILABLE' })
    child.stdin.on('error', () => undefined)
    child.stdout.on('data', (chunk: Buffer) => {
      if (failure) return
      if (output.length + chunk.length > maxFrame + 1) { terminate('PROTOCOL_ERROR'); return }
      output = Buffer.concat([output, chunk])
    })
    child.once('close', exitCode => {
      clearTimeout(timeout)
      clearTimeout(waitForExit)
      if (failure) { reject(new Error(failure)); return }
      try { resolve(decodeMaintenance(output, request, exitCode)) }
      catch { reject(new Error('PROTOCOL_ERROR')) }
    })
    child.stdin.end(input + '\n')
  })
}

function backendStatus(url: string, token: string): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    const fail = () => reject(new Error('HEALTH_CHECK_FAILED'))
    const request = get(url, {
      headers: { [sessionHeader]: token }, agent: false, signal: AbortSignal.timeout(4_000),
    }, response => {
      if (response.statusCode !== 200) { response.destroy(); fail(); return }
      let body = ''
      response.setEncoding('utf8')
      response.on('data', (chunk: string) => {
        body += chunk
        if (body.length > 4096) { response.destroy(); fail() }
      })
      response.on('error', fail)
      response.on('end', () => {
        try {
          const parsed: unknown = JSON.parse(body)
          if (!parsed || typeof parsed !== 'object') { fail(); return }
          resolve(parsed as Record<string, unknown>)
        } catch { fail() }
      })
    })
    request.on('error', fail)
  })
}

export class BackendProcess implements CredentialTransport {
  readonly token = randomBytes(32).toString('hex')
  origin?: string
  configurationIssue?: ConfigurationIssue
  private child?: ChildProcessWithoutNullStreams
  private exited?: Promise<void>
  private childExited = false
  private stopping?: Promise<void>
  private readonly controlReplies = new Map<string, (message?: Record<string, unknown>) => void>()
  private controlFailed = false

  constructor(private readonly options: BackendOptions) {}

  get available(): boolean {
    return Boolean(this.origin && !this.childExited && !this.stopping)
  }

  async start(onUnexpectedExit: () => void): Promise<string> {
    const child = spawnBackend(this.options)
    this.child = child
    child.stdin.on('error', () => undefined)
    this.exited = new Promise(resolve => child.once('close', () => {
      this.childExited = true
      for (const complete of this.controlReplies.values()) complete()
      resolve()
    }))
    child.once('exit', () => {
      this.childExited = true
      if (this.origin && !this.stopping) onUnexpectedExit()
    })

    const timeoutMs = this.options.startupTimeoutMs ?? 30_000
    try {
      const port = await new Promise<number>((resolve, reject) => {
        const timeout = setTimeout(() => reject(new Error('STARTUP_TIMEOUT')), timeoutMs)
        const fail = (code: string) => {
          clearTimeout(timeout)
          if (ready) {
            this.controlFailed = true
            buffer = Buffer.alloc(0)
            for (const complete of this.controlReplies.values()) complete()
          } else {
            reject(new Error(code))
          }
        }
        child.on('error', () => fail('SIDECAR_UNAVAILABLE'))
        child.once('close', () => fail('SIDECAR_EXITED'))
        let buffer = Buffer.alloc(0)
        let ready = false
        child.stdout.on('data', (chunk: Buffer) => {
          if (this.controlFailed) return
          buffer = Buffer.concat([buffer, chunk])
          let newline: number
          while ((newline = buffer.indexOf(10)) !== -1) {
            if (newline > maxFrame) { fail('PROTOCOL_ERROR'); return }
            const line = buffer.subarray(0, newline)
            buffer = buffer.subarray(newline + 1)
            try {
              const frame = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(line))
              if (!frame || typeof frame !== 'object') { fail('PROTOCOL_ERROR'); return }
              if (ready) {
                if (frame.type === 'task_failure') {
                  try { this.options.onTaskFailure?.(frame) } catch { /* Diagnostics must leave the control channel usable. */ }
                } else if (typeof frame.requestId === 'string') {
                  this.controlReplies.get(frame.requestId)?.(frame)
                }
                continue
              }
              if (frame.type === 'failed') {
                if (frame.code === 'CONFIG_INVALID') this.configurationIssue = configurationIssue(frame)
                fail(failureCodes.has(frame.code) ? frame.code : 'STARTUP_FAILED')
                return
              }
              if (frame.type === 'progress' && frame.stage === 'workspace') continue
              if (frame.type !== 'ready' || frame.protocolVersion !== protocolVersion ||
                !Number.isInteger(frame.port) || frame.port < 1 || frame.port > 65535) {
                fail('PROTOCOL_ERROR')
                return
              }
              if (frame.version !== this.options.appVersion) { fail('VERSION_MISMATCH'); return }
              ready = true
              clearTimeout(timeout)
              resolve(frame.port)
              continue
            } catch {
              fail('PROTOCOL_ERROR')
              return
            }
          }
          if (buffer.length > maxFrame) fail('PROTOCOL_ERROR')
        })
        const { workspaceRoot, assetsDir, configDir, appVersion, geminiKey } = this.options
        const frame = JSON.stringify({
          type: 'launch', protocolVersion, hostPid: process.pid, workspaceRoot, assetsDir, configDir, appVersion,
          geminiKey, token: this.token,
        })
        this.options.geminiKey = undefined
        if (Buffer.byteLength(frame) > maxFrame) { fail('PROTOCOL_ERROR'); return }
        child.stdin.write(frame + '\n')
      })
      const origin = `http://127.0.0.1:${port}`
      const health = await backendStatus(origin + '/healthz', this.token)
      const version = await backendStatus(origin + '/api/v1/version', this.token)
      if (health.status !== 'ok' || health.service !== 'narravant' || version.version !== this.options.appVersion ||
        this.childExited || this.stopping) throw new Error('HEALTH_CHECK_FAILED')
      this.origin = origin
      return origin
    } catch (error) {
      await this.stop()
      throw error
    }
  }

  async send(frame: CredentialCommand): Promise<CredentialState> {
    const response = await this.requestControl(frame)
    if (response.type !== 'credential' || response.revision !== frame.revision ||
      (response.state !== 'unknown' && response.state !== 'prepared' &&
        response.state !== 'applied' && response.state !== 'aborted')) throw new Error('PROTOCOL_ERROR')
    return response.state
  }

  async effectiveModels(): Promise<{ text: string; voice: string; overrides: [string, string][] }> {
    const result = await this.requestControl({ type: 'settings_status' })
    if (result.type !== 'settings' || typeof result.text !== 'string' || typeof result.voice !== 'string' ||
      !Array.isArray(result.overrides) || result.overrides.length > 100 ||
      !result.overrides.every(pair => Array.isArray(pair) && pair.length === 2 && pair.every(field => typeof field === 'string'))) {
      throw new Error('PROTOCOL_ERROR')
    }
    return { text: result.text, voice: result.voice, overrides: result.overrides as [string, string][] }
  }

  private requestControl(frame: CredentialCommand | { type: 'settings_status' }): Promise<Record<string, unknown>> {
    return new Promise((resolve, reject) => {
      const input = this.child?.stdin
      if (!this.available || !input?.writable || this.controlFailed) { reject(new Error('SIDECAR_UNAVAILABLE')); return }
      const requestId = randomUUID()
      const complete = (message?: Record<string, unknown>) => {
        clearTimeout(timer)
        this.controlReplies.delete(requestId)
        if (message) resolve(message)
        else reject(new Error('CONTROL_UNAVAILABLE'))
      }
      const timer = setTimeout(complete, 1500)
      this.controlReplies.set(requestId, complete)
      input.write(JSON.stringify({ ...frame, requestId }) + '\n', error => { if (error) complete() })
    })
  }

  stop(): Promise<void> {
    this.stopping ??= this.stopChild().catch(error => {
      this.stopping = undefined
      throw error
    })
    return this.stopping
  }

  private async stopChild(): Promise<void> {
    const child = this.child
    if (!child || !this.exited || this.childExited) return
    if (child.stdin.writable) child.stdin.end('{"type":"shutdown"}\n')
    if (await Promise.race([this.exited.then(() => true), delay(8_000, false, { ref: false })])) return
    await forceStop(child)
    if (!await Promise.race([this.exited.then(() => true), delay(3_000, false, { ref: false })])) {
      throw new Error('SIDECAR_STOP_FAILED')
    }
  }
}

function configurationIssue(frame: Record<string, unknown>): ConfigurationIssue {
  const position = (value: unknown) =>
    typeof value === 'number' && Number.isInteger(value) && value > 0 && value <= 1_000_000 ? value : undefined
  return {
    line: position(frame.line), column: position(frame.column),
    setting: typeof frame.setting === 'string' && /^[\w.*-]{1,120}$/.test(frame.setting) ? frame.setting : undefined,
  }
}
