// The server issues a token with each upload. Whoever holds it can search that
// repository, so it stays in this browser and is sent only to the RepoMind API.
const STORAGE_KEY = 'repomind.session'

export const SESSION_HEADER = 'X-RepoMind-Session'

export function getSession() {
  return window.localStorage.getItem(STORAGE_KEY) || ''
}

export function setSession(token) {
  window.localStorage.setItem(STORAGE_KEY, token)
}

export function clearSession() {
  window.localStorage.removeItem(STORAGE_KEY)
}
