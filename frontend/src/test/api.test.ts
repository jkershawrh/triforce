import { afterEach, expect, it, vi } from 'vitest'
import { apiFetch } from '../api'

afterEach(() => vi.unstubAllGlobals())

it('rejects upstream failures instead of letting a demo complete', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{"detail":"Inference failed"}', {status: 502})))
  await expect(apiFetch('/healthcare/api/v1/pipeline')).rejects.toThrow('Inference failed')
})

it('rejects non-JSON proxy failures', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('<html>bad gateway</html>', {status: 502})))
  await expect(apiFetch('/litellm/v1/chat/completions')).rejects.toThrow('502')
})

it('passes successful responses through unchanged', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{"classification":"progress_note"}')))
  expect(await (await apiFetch('/healthcare/api/v1/classify')).json()).toEqual({classification: 'progress_note'})
})
