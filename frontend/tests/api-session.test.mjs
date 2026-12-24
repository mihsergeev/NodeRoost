import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import {
  api,
  ApiError,
  changePassword,
  createApiKey,
  disable2FA,
  downloadBackup,
  downloadCa,
  elevate,
  enable2FA,
  enrollNode,
  getToken,
  isElevated,
  isNoAnswer,
  isSessionChanged,
  keyExpired,
  putPolicyRules,
  refreshDirections,
  reusedIds,
  serverNow,
  setNodeTags,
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

test('server refusals are translated, substituted values and validation lists included', async (t) => {
  let detail
  t.mock.method(globalThis, 'fetch', async () => Response.json({ detail }, { status: 400 }))
  const message = async (value) => {
    detail = value
    return (await api('/api/nodes').catch((e) => e)).message
  }
  assert.equal(await message('Имя уже занято другой нодой'), 'Имя уже занято другой нодой')
  localStorage.setItem('noderoost_lang', 'en')
  try {
    assert.equal(await message('Имя уже занято другой нодой'), 'Another node already uses this name')
    assert.equal(await message('Вебхук: Имя не резолвится'), 'Webhook: The name does not resolve')
    assert.equal(await message('Некорректный адрес: $&'), 'Invalid address: $&')
    assert.equal(
      await message([
        { msg: 'Value error, Порт 70000 вне диапазона 1–65535' },
        { msg: 'Value error, id ноды должен быть числом' },
      ]),
      'Port 70000 is outside the range 1-65535; the node id must be a number',
    )
    assert.equal(await message('stepup_required'), 'stepup_required')
    assert.equal(await message('чего нет в списке'), 'чего нет в списке')
  } finally {
    localStorage.removeItem('noderoost_lang')
  }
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

const ELEVATION = 'X-Noderoost-Elevation'

// Сервер, который выдает подтверждение и запоминает заголовки запросов.
function mockElevation(t, reply = () => Response.json({})) {
  const calls = []
  t.mock.method(globalThis, 'fetch', async (path, init = {}) => {
    calls.push({ path, body: init.body && JSON.parse(init.body), elevation: init.headers[ELEVATION] })
    return path === '/api/auth/step-up'
      ? Response.json({ elevation_token: 'fixture-elevation', expires_in: 300 })
      : reply(path)
  })
  return calls
}

test('one confirmation goes with every widening request and only with them', async (t) => {
  const calls = mockElevation(t)

  await enrollNode('web-1', 'linux')
  assert.equal(isElevated(), false)
  await elevate('fixture-password', '123456')
  assert.equal(isElevated(60_000), true)
  await enrollNode('web-1', 'linux')
  await putPolicyRules([], 'rev')
  await api('/api/nodes')
  await createApiKey(30, 'fixture-password')

  assert.deepEqual(calls[1].body, { password: 'fixture-password', otp: '123456' })
  assert.deepEqual(
    calls.map((c) => c.elevation),
    [undefined, undefined, 'fixture-elevation', 'fixture-elevation', undefined, undefined],
  )
  // пароль уходит только в обмен на подтверждение, сам токен - только заголовком
  assert.deepEqual(calls[2].body, { name: 'web-1', os: 'linux' })
  assert.equal([...storage.values()].join().includes('fixture-elevation'), false)
})

test('a new session or a refusal forgets the confirmation', async (t) => {
  let refuse = false
  mockElevation(t, () =>
    refuse ? Response.json({ detail: 'stepup_required' }, { status: 400 }) : Response.json({}),
  )

  await elevate('fixture-password')
  setToken('other-session')
  assert.equal(isElevated(), false)

  await elevate('fixture-password')
  refuse = true
  await assert.rejects(putPolicyRules([], 'rev'), { message: 'stepup_required' })
  assert.equal(isElevated(), false)
})

test('an operation error keeps the confirmation for the retry', async (t) => {
  mockElevation(t, () => Response.json({ detail: 'conflict' }, { status: 409 }))

  await elevate('fixture-password')
  await assert.rejects(putPolicyRules([], 'rev'), { status: 409 })
  assert.equal(isElevated(), true)
})

test('a confirmation that arrives after signing out is dropped', async (t) => {
  const response = Promise.withResolvers()
  t.mock.method(globalThis, 'fetch', () => response.promise)

  const request = elevate('fixture-password')
  setToken(null)
  response.resolve(Response.json({ elevation_token: 'fixture-elevation', expires_in: 300 }))

  await assert.rejects(request, { name: 'AbortError' })
  assert.equal(isElevated(), false)
})

test('checking addresses sends no confirmation until the warning was shown', async (t) => {
  const calls = mockElevation(t, () => Response.json({ directions: [] }))

  await elevate('fixture-password')
  await refreshDirections()
  await refreshDirections(true)
  assert.deepEqual(
    calls.filter((c) => c.path === '/api/routing/refresh').map((c) => c.elevation),
    [undefined, 'fixture-elevation'],
  )
})

test('a refusal for a reused node id carries its code and ids', async (t) => {
  const msg =
    'Эта нода получила id, который раньше принадлежал другой машине. Сначала примите машину в карточке ноды: настройки прежней будут сняты.'
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ detail: { msg, code: 'node_id_reused', ids: ['5'] } }, { status: 409 }),
  )
  const err = await api('/api/nodes/5/meta').catch((e) => e)
  assert.ok(err instanceof ApiError)
  assert.equal(err.message, msg)
  assert.deepEqual(reusedIds(err), ['5'])
  assert.equal(reusedIds(new ApiError('conflict', 409)), null)
  localStorage.setItem('noderoost_lang', 'en')
  try {
    await assert.rejects(api('/api/nodes/5/meta'), { message: /Accept the machine in the node card/ })
  } finally {
    localStorage.removeItem('noderoost_lang')
  }
})

test('a successful status with a broken body is a failure, an empty answer is not', async (t) => {
  const reply = t.mock.method(globalThis, 'fetch', async () => new Response('{"nodes": [', { status: 200 }))
  await assert.rejects(api('/api/nodes'), (err) => {
    assert.ok(err instanceof ApiError && isNoAnswer(err))
    assert.equal(err.message, 'Не удалось получить ответ панели. Проверьте связь и повторите.')
    return true
  })
  await assert.rejects(api('/api/nodes/1', { method: 'POST' }), /Действие могло выполниться/)
  reply.mock.mockImplementation(async () => new Response(null, { status: 204 }))
  assert.equal(await api('/api/nodes/1', { method: 'DELETE' }), undefined)
  reply.mock.mockImplementation(async () => new Response('<html>502</html>', { status: 502 }))
  await assert.rejects(api('/api/nodes'), { status: 502, message: 'Ошибка HTTP 502' })
})

test('a lost connection is explained in the interface language, an abort stays an abort', async (t) => {
  const reply = t.mock.method(globalThis, 'fetch', async () => {
    throw new TypeError('Failed to fetch')
  })
  await assert.rejects(api('/api/nodes'), { status: 0, message: /Проверьте связь/ })
  storage.set('noderoost_lang', 'en')
  t.after(() => storage.delete('noderoost_lang'))
  await assert.rejects(api('/api/nodes'), { message: /Check the connection/ })
  await assert.rejects(downloadCa(), { message: /Check the connection/ })
  for (const name of ['AbortError', 'TimeoutError']) {
    reply.mock.mockImplementation(async () => {
      throw new DOMException('stopped', name)
    })
    await assert.rejects(api('/api/nodes'), { name })
  }
})

test('the server clock is taken from its answers, small differences are ignored', async (t) => {
  const answer = (offset) => async () =>
    Response.json([], { headers: { Date: new Date(Date.now() + offset).toUTCString() } })
  const reply = t.mock.method(globalThis, 'fetch', answer(3 * 3_600_000))
  const near = (offset) => assert.ok(Math.abs(serverNow() - Date.now() - offset) < 2_000)
  await api('/api/nodes')
  near(3 * 3_600_000)
  assert.equal(keyExpired({ expires_at: new Date(Date.now() + 3_600_000).toISOString() }), true)
  reply.mock.mockImplementation(async () => Response.json([]))
  await api('/api/nodes')
  near(3 * 3_600_000)
  reply.mock.mockImplementation(answer(-5_000))
  await api('/api/nodes')
  near(0)
  assert.equal(keyExpired({ expires_at: new Date(Date.now() + 3_600_000).toISOString() }), false)
})

test('a 401 waits for the token another tab is changing', async (t) => {
  t.after(() => storage.delete('noderoost_token_rotation'))
  t.mock.method(globalThis, 'fetch', async () => unauthorized())
  storage.set('noderoost_token_rotation', String(Date.now()))
  setTimeout(() => {
    storage.set('noderoost_token', 'new-session')
    storage.delete('noderoost_token_rotation')
  }, 150)
  await assert.rejects(api('/api/nodes'), (err) => isSessionChanged(err))
  assert.equal(getToken(), 'new-session')
  // соседняя вкладка закрылась посреди смены - вечно не ждем
  storage.set('noderoost_token_rotation', String(Date.now() - 60_000))
  await assert.rejects(api('/api/nodes'), { status: 401 })
})

test('node roles are sent with the roles the window was opened with', async (t) => {
  const request = t.mock.method(globalThis, 'fetch', async () => Response.json({}))
  await setNodeTags('1', ['tag:web', 'tag:db'], ['tag:web'])
  assert.deepEqual(JSON.parse(request.mock.calls[0].arguments[1].body), {
    tags: ['tag:web', 'tag:db'],
    base: ['tag:web'],
  })
})

test('built-in validation texts follow the interface language', async (t) => {
  t.after(() => storage.delete('noderoost_lang'))
  const answer = (msg) => t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: [{ msg }] }, { status: 422 }))
  answer('String should have at most 128 characters')
  await assert.rejects(api('/api/x'), { message: 'Слишком длинное значение: не больше 128 знаков' })
  answer('List should have at most 500 items after validation, not 509')
  storage.set('noderoost_lang', 'en')
  await assert.rejects(api('/api/x'), { message: 'Too many entries: at most 500 allowed' })
})
