import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { apiRequest, getErrorMessage } from './api'
import { getSession, setSession } from './session'

const respond = (status, body) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

describe('apiRequest', () => {
  beforeEach(() => vi.stubGlobal('fetch', vi.fn(async () => respond(200, { ok: true }))))
  afterEach(() => {
    vi.unstubAllGlobals()
    window.localStorage.clear()
  })

  const sentHeaders = () => fetch.mock.calls[0][1].headers

  it('sends the session only when there is one', async () => {
    await apiRequest('/repo')
    expect(sentHeaders()).toBeUndefined()

    fetch.mockClear()
    setSession('token-1')
    await apiRequest('/search', { headers: { 'Content-Type': 'application/json' } })
    expect(sentHeaders()).toEqual({ 'Content-Type': 'application/json', 'X-RepoMind-Session': 'token-1' })
  })

  it('drops the session when the server has unloaded the repository', async () => {
    setSession('token-1')
    fetch.mockResolvedValue(respond(410, { detail: 'Upload it again.' }))
    await expect(apiRequest('/repo')).rejects.toMatchObject({ status: 410, message: 'Upload it again.' })
    expect(getSession()).toBe('')
  })

  it('keeps the session on other errors', async () => {
    setSession('token-1')
    fetch.mockResolvedValue(respond(413, { detail: 'Upload is over the 30 MiB limit' }))
    await expect(apiRequest('/upload-repo')).rejects.toMatchObject({ status: 413 })
    expect(getSession()).toBe('token-1')
  })

  it('reports an unreachable server without a status', async () => {
    fetch.mockRejectedValue(new TypeError('Failed to fetch'))
    const error = await apiRequest('/repo').catch((caught) => caught)
    expect(error.status).toBeUndefined()
    expect(getErrorMessage(error)).toMatch(/Unable to reach the API/)
  })
})
