import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { getSession, setSession } from '../../lib/session'
import { Workspace } from './Workspace'

vi.mock('@monaco-editor/react', () => ({ default: ({ value }) => <pre>{value}</pre> }))

const DEMO = { name: 'flask-3.0.3', source: 'demo', chunk_count: 1624 }
const MINE = { name: 'my-app', source: 'upload', chunk_count: 12 }
const RESULT = {
  id: 'a', file_name: 'sessions.py', path: 'src/flask/sessions.py', symbol_name: 'open_session',
  symbol_kind: 'function', start_line: 1, end_line: 2, score: 9, confidence: null, explanation: 'Matched.',
  preview: 'def open_session', code: '', language: 'python', source: 'local',
}

// A small stand-in for the server: replies depend on the session, as the real ones do.
let uploadReply
let sessionAlive

const reply = (status, body) =>
  new Response(status === 204 ? null : JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })

beforeEach(() => {
  sessionAlive = true
  uploadReply = () => reply(200, { message: 'ok', chunk_count: 12, session: 'token-1', repo: MINE })
  vi.stubGlobal('fetch', vi.fn(async (url, { method, headers }) => {
    const path = new URL(url).pathname.replace('/api', '')
    if (path === '/upload-repo') return uploadReply()
    if (method === 'DELETE') return reply(204)
    const session = headers?.['X-RepoMind-Session']
    if (session && !sessionAlive) return reply(410, { detail: 'Your uploaded repository is no longer loaded.' })
    if (path === '/repo') return reply(200, session ? MINE : DEMO)
    if (path === '/tree') return reply(200, [{ id: 'f', name: session ? 'mine.py' : 'flask.py', type: 'file' }])
    if (path === '/search') return reply(200, { results: [RESULT], message: null })
    return reply(200, { path: RESULT.path, content: 'code', language: 'python' })
  }))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  window.localStorage.clear()
})

const open = async () => {
  const { container } = render(<Workspace onBack={() => {}} />)
  await screen.findByText(/flask\.py|mine\.py/)
  return container
}
const upload = (container) =>
  fireEvent.change(container.querySelector('input[type=file]'), { target: { files: [new File(['x'], 'p.zip')] } })
const search = (text) => {
  fireEvent.change(screen.getByPlaceholderText(/Ask a question/), { target: { value: text } })
  fireEvent.click(screen.getByRole('button', { name: 'Search' }))
}

it('opens on the demo, and an example question searches it in one click', async () => {
  await open()
  expect(screen.getByText('Demo repository')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'where is the session cookie signed' }))
  expect(await screen.findByText('Keyword match')).toBeTruthy()
})

it('clears "Upload rejected" on the next search', async () => {
  uploadReply = () => reply(413, { detail: 'Upload is over the 30 MiB limit' })
  const container = await open()
  upload(container)
  expect(await screen.findByText('Upload rejected')).toBeTruthy()
  expect(screen.getByText('flask.py')).toBeTruthy()

  search('sessions')
  await screen.findByText('Keyword match')
  expect(screen.queryByText('Upload rejected')).toBeNull()
})

it('switches to an uploaded repository and back to the demo', async () => {
  const container = await open()
  upload(container)
  expect(await screen.findByText('mine.py')).toBeTruthy()
  expect(getSession()).toBe('token-1')
  expect(screen.queryByRole('button', { name: 'register a blueprint' })).toBeNull()

  fireEvent.click(screen.getByRole('button', { name: 'Back to Demo' }))
  expect(await screen.findByText('flask.py')).toBeTruthy()
  expect(getSession()).toBe('')
})

it('explains an unloaded upload and falls back to the demo', async () => {
  setSession('token-1')
  await open()
  sessionAlive = false
  search('sessions')
  expect(await screen.findByText(/no longer loaded/)).toBeTruthy()
  await waitFor(() => expect(screen.getByText('flask.py')).toBeTruthy())
  expect(screen.queryByText('Backend Offline')).toBeNull()
})

it('does the same when the upload is already gone on page load', async () => {
  setSession('token-1')
  sessionAlive = false
  await open()
  expect(screen.getByText('flask.py')).toBeTruthy()
  expect(screen.getByText(/no longer loaded/)).toBeTruthy()
})
