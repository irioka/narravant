const releases = 'https://github.com/irioka/narravant/releases'
const versionPattern = /^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})$/

type UpdateResult =
  | { status: 'empty' | 'failed' | 'current' }
  | { status: 'available'; version: string; notes: string; download?: string }

function versionNumber(version: string) {
  return version.split('.').reduce((number, component) => number * 1000000n + BigInt(component), 0n)
}

export async function checkForUpdates(
  current: string, platform: string, arch: string, request = fetch,
): Promise<UpdateResult> {
  try {
    const response = await request('https://api.github.com/repos/irioka/narravant/releases/latest', {
      headers: { Accept: 'application/vnd.github+json', 'User-Agent': 'NARRAVANT' },
      redirect: 'error', signal: AbortSignal.timeout(10000),
    })
    if (response.status === 404) return { status: 'empty' }
    if (!response.ok) return { status: 'failed' }
    const data: unknown = await response.json()
    if (!data || typeof data !== 'object' || !('tag_name' in data) || typeof data.tag_name !== 'string'
      || !('draft' in data) || data.draft !== false || !('prerelease' in data) || data.prerelease !== false) {
      return { status: 'empty' }
    }
    const tag = data.tag_name
    const version = tag.replace(/^v/, '')
    if (!versionPattern.test(version)) return { status: 'empty' }
    if (!versionPattern.test(current)) return { status: 'failed' }
    if (versionNumber(version) <= versionNumber(current)) return { status: 'current' }
    const suffix = platform === 'win32' && arch === 'x64' ? 'win-x64.zip'
      : platform === 'darwin' && arch === 'arm64' ? 'mac-arm64.dmg' : undefined
    const file = `NARRAVANT-${version}-${suffix}`
    const found = suffix && 'assets' in data && Array.isArray(data.assets) && data.assets.some(asset => asset?.name === file)
    // Only open URLs constructed here, even if the release contains external URLs.
    return { status: 'available', version, notes: `${releases}/tag/${tag}`,
      download: found ? `${releases}/download/${tag}/${file}` : undefined }
  } catch {
    return { status: 'failed' }
  }
}
