/** Reject failed HTTP calls before a demo can mark them complete. */
export async function apiFetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
  const response = await fetch(input, { ...init, signal: init.signal ?? AbortSignal.timeout(115000) })
  if (!response.ok) {
    let detail = `Request failed (${response.status})`
    try { const data = await response.json(); if (typeof data.detail === 'string') detail = data.detail } catch { /* non-JSON proxy error */ }
    throw new Error(detail)
  }
  return response
}
