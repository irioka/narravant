export const sessionHeader = 'X-Narravant-Session'

export interface RendererBoundary {
  owner: number
  origin?: string
  setupUrl?: string
}

export function permitsRequest(
  boundary: RendererBoundary,
  details: { url: string; webContentsId?: number; initiatorOrigin?: string; resourceType?: string },
): boolean {
  if (
    details.webContentsId !== boundary.owner || details.resourceType === 'subFrame' ||
    (details.initiatorOrigin != null && details.initiatorOrigin !== boundary.origin)
  ) return false
  const url = URL.parse(details.url)
  if (!url || url.username || url.password) return false
  return (url.protocol === 'http:' && url.origin === boundary.origin) ||
    (url.protocol === 'ws:' && 'http://' + url.host === boundary.origin)
}

export function permitsIpc(owner: number, url: string, boundary: RendererBoundary): boolean {
  if (owner !== boundary.owner) return false
  if (boundary.setupUrl) return url === boundary.setupUrl
  const source = URL.parse(url)
  return Boolean(boundary.origin && source?.origin === boundary.origin &&
    /^\/(?:analysis\/[A-Za-z0-9_-]+)?$/.test(source.pathname))
}
