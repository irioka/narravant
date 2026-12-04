import { randomUUID } from 'node:crypto'
import * as fs from 'node:fs/promises'
import { dirname, join } from 'node:path'

type CredentialStatus =
  | { status: 'missing' | 'unavailable' | 'unreadable' }
  | { status: 'configured'; length: number }
type LoadedCredential =
  | { status: 'missing' | 'unavailable' | 'unreadable' }
  | { status: 'configured'; key: string }
export type CredentialState = 'unknown' | 'prepared' | 'applied' | 'aborted'
export type CredentialCommand =
  | { type: 'credential_prepare'; revision: number; key: string | null }
  | { type: 'credential_apply' | 'credential_abort' | 'credential_status'; revision: number }

export interface CredentialTransport {
  send(frame: CredentialCommand): Promise<CredentialState>
}

interface Protection {
  available(): Promise<boolean>
  encrypt(key: string): Promise<Buffer>
  decrypt(data: Buffer): Promise<string>
}

interface PendingResolution {
  transport: CredentialTransport
  frame: CredentialCommand
  state: CredentialState
}

export function validCredential(key: unknown): key is string {
  return typeof key === 'string' && key.length > 0 && key.length <= 4096 &&
    key.trim() === key && !/[\x00-\x20\x7f]/.test(key)
}

function missing(error: unknown): boolean {
  return (error as NodeJS.ErrnoException | undefined)?.code === 'ENOENT'
}

export class CredentialStore {
  private status: CredentialStatus = { status: 'missing' }
  private revision = 0
  private queue: Promise<unknown> = Promise.resolve()
  private pending?: PendingResolution

  constructor(
    private readonly file: string,
    private readonly protection: Protection,
    private readonly disk: Pick<typeof fs, 'readFile' | 'mkdir' | 'writeFile' | 'rename' | 'unlink'> = fs,
  ) {}

  get current(): CredentialStatus {
    return this.status
  }

  async load(): Promise<LoadedCredential> {
    this.pending = undefined
    let data: Buffer
    try {
      data = await this.disk.readFile(this.file)
    } catch (error) {
      return this.status = { status: missing(error) ? 'missing' : 'unreadable' }
    }
    try {
      if (!await this.protection.available()) return this.status = { status: 'unavailable' }
    } catch {
      return this.status = { status: 'unavailable' }
    }
    try {
      if (data.length > 64 * 1024) throw new Error('Invalid ciphertext size')
      const key = await this.protection.decrypt(data)
      if (!validCredential(key)) throw new Error('Invalid credential')
      this.status = { status: 'configured', length: key.length }
      return { status: 'configured', key }
    } catch {
      return this.status = { status: 'unreadable' }
    }
  }

  whenIdle(): Promise<unknown> {
    return this.queue
  }

  change(key: string | null, transport: CredentialTransport): Promise<CredentialStatus> {
    const operation = this.queue.then(() => this.replace(key, transport))
    this.queue = operation.catch(() => undefined)
    return operation
  }

  private async confirm(transport: CredentialTransport, frame: CredentialCommand, expected: CredentialState): Promise<void> {
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        if (await transport.send(frame) === expected) return
      } catch { /* A response may be lost after the backend has applied the command. */ }
      try {
        if (await transport.send({ type: 'credential_status', revision: frame.revision }) === expected) return
      } catch { /* Retry the same revision. */ }
    }
    throw new Error('CREDENTIAL_RECOVERY_REQUIRED')
  }

  private async settle(resolution: PendingResolution): Promise<void> {
    this.pending = resolution
    await this.confirm(resolution.transport, resolution.frame, resolution.state)
    this.pending = undefined
  }

  private async replace(key: string | null, transport: CredentialTransport): Promise<CredentialStatus> {
    if (key !== null && !validCredential(key)) throw new Error('CREDENTIAL_INVALID')
    if (this.pending) await this.settle(this.pending)
    let available = false
    try { available = await this.protection.available() } catch { /* The OS store can fail to initialize. */ }
    if (key !== null && !available) throw new Error('CREDENTIAL_UNAVAILABLE')

    let staged: string | undefined
    try {
      if (key !== null) {
        const encrypted = await this.protection.encrypt(key)
        await this.disk.mkdir(dirname(this.file), { recursive: true, mode: 0o700 })
        staged = join(dirname(this.file), `.gemini-${randomUUID()}.tmp`)
        await this.disk.writeFile(staged, encrypted, { flag: 'wx', mode: 0o600, flush: true })
      }
    } catch {
      if (staged) await this.disk.unlink(staged).catch(() => undefined)
      throw new Error('CREDENTIAL_SAVE_FAILED')
    }

    const revision = ++this.revision
    try {
      await this.confirm(transport, { type: 'credential_prepare', revision, key }, 'prepared')
      if (staged) {
        await this.disk.rename(staged, this.file)
      } else {
        await this.disk.unlink(this.file).catch(error => { if (!missing(error)) throw error })
      }
    } catch (error) {
      if (staged) await this.disk.unlink(staged).catch(() => undefined)
      await this.settle({ transport, frame: { type: 'credential_abort', revision }, state: 'aborted' })
      throw new Error(error instanceof Error && error.message === 'CREDENTIAL_RECOVERY_REQUIRED'
        ? 'CREDENTIAL_UNAVAILABLE' : 'CREDENTIAL_SAVE_FAILED')
    }
    this.status = key === null ? { status: 'missing' } : { status: 'configured', length: key.length }
    await this.settle({ transport, frame: { type: 'credential_apply', revision }, state: 'applied' })
    return this.status
  }
}
