import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import {
  api,
  ApiError,
  changePassword,
  disable2FA,
  downloadBackup,
  downloadCa,
  enable2FA,
  enrollNode,
  getToken,
  putPolicyRules,
  setToken,
} from '../src/api.ts'

const storage = new Map()
Object.defineProperty(globalThis, 'localStorage', {
  value: {
    getItem: (key) => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: (key) => storage.delete(key),
  },
})

beforeEach(() => setToken('old-session'))

const unauthorized = () => Response.json({ detail: 'Unauthorized' }, { status: 401 })
const newToken = () => Response.json({ access_token: 'new-session' })

test('a late 401 from an old token cannot sign out the current session', async (t) => {
  const response = Promise.withResolvers()
  t.mock.method(globalThis, 'fetch', () => response.promise)

  const request = api('/api/nodes')
  setToken('new-session')
  response.resolve(unauthorized())

  await assert.rejects(request, { name: 'AbortError' })
})

test('a backup download cannot finish after signing out', async (t) => {
  const response = Promise.withResolvers()
  t.mock.method(globalThis, 'fetch', () => response.promise)

  const request = downloadBackup('backup.tar')
  setToken(null)
  response.resolve(new Response(new Blob(['backup contents'])))

  await assert.rejects(request, { name: 'AbortError' })
})

test('a 401 received during password rotation waits for the new token', async (t) => {
  const response = Promise.withResolvers()
  t.mock.method(globalThis, 'fetch', async (path) =>
    path === '/api/auth/password' ? response.promise : unauthorized(),
  )

  const change = changePassword('old-password', 'new-password')
  const request = assert.rejects(api('/api/nodes'), { name: 'AbortError' })
  await new Promise((resolve) => setImmediate(resolve))
  response.resolve(newToken())

  await change
  await request
  assert.equal(getToken(), 'new-session')
})

test('a current 401 still propagates if password rotation fails', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => unauthorized())

  const change = changePassword('old-password', 'new-password')
  const isUnauthorized = (err) => err instanceof ApiError && err.status === 401
  await Promise.all([
    assert.rejects(change, isUnauthorized),
    assert.rejects(api('/api/nodes'), isUnauthorized),
  ])
  assert.equal(getToken(), 'old-session')
})

test('a late password response cannot restore a signed-out session', async (t) => {
  const response = Promise.withResolvers()
  t.mock.method(globalThis, 'fetch', () => response.promise)

  const change = changePassword('old-password', 'new-password')
  setToken(null)
  response.resolve(newToken())

  await assert.rejects(change, { name: 'AbortError' })
  assert.equal(getToken(), null)
})

test('a CA download without a session reports 401 instead of sending an empty bearer', async (t) => {
  setToken(null)
  let headers
  t.mock.method(globalThis, 'fetch', async (_path, init) => {
    headers = init.headers
    return unauthorized()
  })

  await assert.rejects(downloadCa(), (err) => err instanceof ApiError && err.status === 401)
  assert.deepEqual(headers, {})
})

test('a CA download cannot finish after signing out', async (t) => {
  const response = Promise.withResolvers()
  t.mock.method(globalThis, 'fetch', () => response.promise)

  const request = downloadCa()
  setToken(null)
  response.resolve(new Response(new Blob(['certificate'])))

  await assert.rejects(request, { name: 'AbortError' })
})

test('the 2FA code goes with the password change only when given', async (t) => {
  const bodies = []
  t.mock.method(globalThis, 'fetch', async (_path, init) => {
    bodies.push(JSON.parse(init.body))
    return newToken()
  })

  await changePassword('old-password', 'new-password')
  setToken('old-session')
  await changePassword('old-password', 'new-password', '123456')

  assert.equal('otp' in bodies[0], false)
  assert.equal(bodies[1].otp, '123456')
})

test('a bare HTTP error follows the interface language', async (t) => {
  t.mock.method(globalThis, 'fetch', async () => new Response('<html>bad gateway</html>', { status: 502 }))
  localStorage.setItem('noderoost_lang', 'en')
  try {
    await assert.rejects(api('/api/nodes'), { message: 'HTTP error 502' })
  } finally {
    localStorage.removeItem('noderoost_lang')
  }
  await assert.rejects(api('/api/nodes'), { message: 'Ошибка HTTP 502' })
})

test('turning 2FA on or off switches to the new token and parallel 401s wait for it', async (t) => {
  for (const [path, toggle] of [
    ['/api/auth/2fa/enable', enable2FA],
    ['/api/auth/2fa/disable', disable2FA],
  ]) {
    setToken('old-session')
    const response = Promise.withResolvers()
    t.mock.method(globalThis, 'fetch', async (url) => (url === path ? response.promise : unauthorized()))

    const change = toggle('123456', 'fixture-password')
    const request = assert.rejects(api('/api/nodes'), { name: 'AbortError' })
    await new Promise((resolve) => setImmediate(resolve))
    response.resolve(Response.json({ enabled: path.endsWith('enable'), access_token: 'new-session' }))

    assert.deepEqual(await change, { enabled: path.endsWith('enable') })
    await request
    assert.equal(getToken(), 'new-session')
    t.mock.restoreAll()
  }
})

test('the step-up password and code go with the request only when given', async (t) => {
  const bodies = []
  t.mock.method(globalThis, 'fetch', async (_path, init) => {
    bodies.push(JSON.parse(init.body))
    return Response.json({})
  })

  await enrollNode('web-1', 'linux')
  await enrollNode('web-1', 'linux', { password: 'fixture-password' })
  await putPolicyRules([], 'rev', { password: 'fixture-password', otp: '123456' })

  assert.deepEqual(bodies[0], { name: 'web-1', os: 'linux' })
  assert.deepEqual(bodies[1], { name: 'web-1', os: 'linux', password: 'fixture-password' })
  assert.deepEqual(bodies[2], { rules: [], revision: 'rev', password: 'fixture-password', otp: '123456' })
})
