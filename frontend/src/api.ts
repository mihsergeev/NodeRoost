import { serverEn } from './serverErrors.ts'

export const TOKEN_KEY = 'noderoost_token'
// Запрос, который завершает остальные сессии и выдает этой новый токен: смена
// пароля, включение и отключение 2FA.
let tokenRotation: { token: string | null; done: Promise<void> } | null = null
const ROTATING_PATHS = new Set(['/api/auth/password', '/api/auth/2fa/enable', '/api/auth/2fa/disable'])

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

// Подтверждение паролем (и кодом 2FA) на 5 минут для операций, которые расширяют
// доступ. Живет только в памяти вкладки: ни в хранилище, ни в куки, ни в адрес не
// попадает, а смена сессии его стирает.
const ELEVATION_HEADER = 'X-Noderoost-Elevation'
let elevation: { token: string; session: string | null; until: number } | null = null

export function setToken(token: string | null) {
  elevation = null
  if (token) {
    localStorage.setItem(TOKEN_KEY, token)
  } else {
    localStorage.removeItem(TOKEN_KEY)
  }
}

export class ApiError extends Error {
  status: number
  // признак отказа из detail-объекта сервера, например «node_id_reused»
  code: string
  ids: string[]

  constructor(message: string, status: number, code = '', ids: string[] = []) {
    super(message)
    this.status = status
    this.code = code
    this.ids = ids
  }
}

// Отказ «id занят другой машиной» (409): правка ждет «Принять машину».
// Возвращает id из отказа, иначе null.
export function reusedIds(err: unknown): string[] | null {
  return err instanceof ApiError && err.status === 409 && err.code === 'node_id_reused' ? err.ids : null
}

// То же для соседних вкладок: метка, что одна из них сейчас меняет токен. Без нее
// 401 в эти доли секунды стирал общий токен и выкидывал на вход обе вкладки.
const ROTATION_KEY = 'noderoost_token_rotation'
const ROTATION_MAX_MS = 30_000

async function otherTabRotation(token: string | null) {
  const running = () => {
    const age = Date.now() - Number(localStorage.getItem(ROTATION_KEY) ?? NaN)
    return age >= 0 && age < ROTATION_MAX_MS
  }
  while (running() && getToken() === token) await new Promise((resolve) => setTimeout(resolve, 100))
}

async function checkUnauthorized(token: string | null, waitForRotation = true) {
  const change = tokenRotation
  if (waitForRotation && change && change.token === token) {
    // Между сменой пароля (или 2FA) на сервере и получением нового токена
    // старые GET могут вернуть 401. Дожидаемся результата смены.
    await change.done.catch(() => {})
  } else if (waitForRotation) {
    await otherTabRotation(token)
  }
  checkSession(token)
}

// Свои немногие строки api.ts переводит сам: i18n.tsx тянет React и JSX, а этот
// модуль node-тесты грузят без сборки. Язык читаем тем же ключом, что и
// провайдер, в момент ошибки - смена языка подхватывается сразу.
const API_EN: Record<string, string> = {
  'Ошибка HTTP {status}': 'HTTP error {status}',
  'Не удалось скачать бэкап': 'Could not download the backup',
  'Сессия изменилась': 'The session has changed',
  'Не удалось получить ответ панели. Проверьте связь и повторите.':
    'No complete response from the panel. Check the connection and try again.',
  'Число не больше {n}': 'The number must be at most {n}',
  'Число не меньше {n}': 'The number must be at least {n}',
  'Слишком много записей: можно не больше {n}': 'Too many entries: at most {n} allowed',
  'Слишком длинное значение: не больше {n} знаков': 'Value is too long: at most {n} characters',
  'Слишком короткое значение: не меньше {n} знаков': 'Value is too short: at least {n} characters',
  'Панель не ответила. Действие могло выполниться: проверьте результат, прежде чем повторять.':
    'The panel did not respond. The action may have been completed: check the result before trying again.',
}
function tr(s: string, params?: Record<string, string | number>): string {
  let lang: string | null = null
  try {
    lang = localStorage.getItem('noderoost_lang')
  } catch {
    // хранилище недоступно - русский по умолчанию
  }
  const text = lang === 'en' ? API_EN[s] ?? serverEn(s) ?? s : s
  return params ? text.replace(/\{(\w+)\}/g, (m, k: string) => (k in params ? String(params[k]) : m)) : text
}

function checkSession(token: string | null) {
  if (getToken() !== token) throw new DOMException(tr('Сессия изменилась'), 'AbortError')
}

// Токен сменили, пока шел запрос (пароль или 2FA в соседней вкладке): это не
// ошибка, фоновой загрузке достаточно повторить с новым.
export function isSessionChanged(err: unknown): boolean {
  return err instanceof DOMException && err.name === 'AbortError'
}

// Запрос без ответа: сеть оборвалась или тело пришло не целиком. status 0 -
// неизвестно, выполнилось ли действие. Прерывание (AbortError, TimeoutError)
// проходит как есть.
async function received<T>(part: Promise<T>, changes: boolean): Promise<T> {
  try {
    return await part
  } catch (err) {
    if (err instanceof DOMException) throw err
    throw new ApiError(
      changes
        ? tr('Панель не ответила. Действие могло выполниться: проверьте результат, прежде чем повторять.')
        : tr('Не удалось получить ответ панели. Проверьте связь и повторите.'),
      0,
    )
  }
}

// Панель не ответила сама: обрыв связи либо отказ прокси. Действие при этом могло
// и выполниться.
export function isNoAnswer(err: unknown): boolean {
  return err instanceof ApiError && [0, 502, 504].includes(err.status)
}

// POST, которые ничего не меняют: повторять их можно не проверяя.
const READ_ONLY_POSTS = new Set(['/api/auth/login', '/api/auth/step-up', '/api/policy/check'])

// Насколько часы сервера впереди часов этого устройства, мс - по заголовку Date.
// Расхождение до 30 секунд не поправляем: Date округлен до секунды, а ответ шел.
let clockSkew = 0

function noteServerTime(res: Response) {
  const skew = Date.parse(res.headers.get('Date') ?? '') - Date.now()
  if (!Number.isNaN(skew)) clockSkew = Math.abs(skew) < 30_000 ? 0 : skew
}

// Время сервера: по нему он снимает доступ, на него же опираются сроки в формах.
export function serverNow(): number {
  return Date.now() + clockSkew
}

// Разбор тела ошибки. FastAPI отдаёт `detail` строкой, а валидация pydantic -
// списком: {detail: [{loc, msg, ...}]}. Пока этот случай не разбирали, человек
// видел «Ошибка HTTP 422» вместо написанного для него объяснения - например, что
// имя ноды это латиница, цифры и дефис.
// Проверки самого pydantic пишут по-английски на любом языке интерфейса.
function builtin(msg: string): string | undefined {
  const m =
    /^(String|List) should have at (most|least) (\d+) (?:character|item)s?|^Input should be (greater|less) than or equal to (-?\d+)/.exec(msg)
  if (!m) return undefined
  const n = m[3] ?? m[5]
  if (m[4]) return m[4] === 'less' ? tr('Число не больше {n}', { n }) : tr('Число не меньше {n}', { n })
  if (m[1] === 'List') return m[2] === 'most' ? tr('Слишком много записей: можно не больше {n}', { n }) : undefined
  return m[2] === 'most' ? tr('Слишком длинное значение: не больше {n} знаков', { n }) : tr('Слишком короткое значение: не меньше {n} знаков', { n })
}

function errorText(body: unknown, status: number): string {
  const detail = (body as { detail?: unknown } | null)?.detail
  if (typeof detail === 'string' && detail.trim()) return tr(detail)
  if (Array.isArray(detail)) {
    const msgs = detail
      .map((e) => {
        // элементом бывает и готовая строка, а не только запись pydantic
        if (typeof e === 'string') return tr(e)
        const m = (e as { msg?: unknown })?.msg
        // pydantic приписывает «Value error, » к тексту нашего валидатора
        return typeof m === 'string' ? builtin(m) ?? tr(m.replace(/^(Value|Type) error,\s*/, '')) : ''
      })
      .filter(Boolean)
    if (msgs.length) return [...new Set(msgs)].join('; ')
  }
  // detail объектом: так выглядит HTTPException(detail={...})
  if (detail && typeof detail === 'object') {
    const d = detail as { msg?: unknown; detail?: unknown; message?: unknown }
    for (const v of [d.msg, d.detail, d.message]) {
      if (typeof v === 'string' && v.trim()) return tr(v)
    }
  }
  return tr('Ошибка HTTP {status}', { status })
}

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(options.headers as Record<string, string> | undefined),
  }
  const token = getToken()
  if (token) headers['Authorization'] = `Bearer ${token}`

  const changes = !!options.method && options.method !== 'GET' && !READ_ONLY_POSTS.has(path)
  const res = await received(fetch(path, { ...options, headers }), changes)
  noteServerTime(res)
  if (res.status === 204) return undefined as T

  // У отказа тело может быть и не JSON (HTML прокси), а успех без разобранного
  // тела - не успех: раньше он уходил дальше как null и очищал списки и окна.
  const body = await (res.ok ? received(res.json(), changes) : res.json().catch(() => null))
  if (res.status === 401 && token) {
    await checkUnauthorized(token, !ROTATING_PATHS.has(path) && path !== '/api/auth/logout')
  }
  if (!res.ok) {
    const detail = (body as { detail?: unknown } | null)?.detail
    const d: { code?: unknown; ids?: unknown } =
      detail && typeof detail === 'object' && !Array.isArray(detail) ? (detail as { code?: unknown; ids?: unknown }) : {}
    throw new ApiError(
      errorText(body, res.status),
      res.status,
      typeof d.code === 'string' ? d.code : '',
      Array.isArray(d.ids) ? d.ids.map(String) : [],
    )
  }
  return body as T
}

export type TrustedDevice = {
  id: number
  label: string
  ip: string
  created_at: string
  last_used_at: string
  expires_at: string
}
export type TrustedDevices = {
  trust_days: number
  current_id: number | null
  devices: TrustedDevice[]
}
// Сколько дней панель помнит устройство (0 - код спрашивается каждый раз).
// Нужно форме входа ДО входа, поэтому ручка открытая и отдаёт одно число.
export function loginOptions(): Promise<{ trust_days: number }> {
  return api<{ trust_days: number }>('/api/auth/login-options')
}
export function getTrustedDevices(): Promise<TrustedDevices> {
  return api<TrustedDevices>('/api/auth/devices')
}
export function setTrustDays(days: number): Promise<TrustedDevices> {
  return api<TrustedDevices>('/api/auth/devices/days', {
    method: 'POST',
    body: JSON.stringify({ days }),
  })
}
export function forgetDevice(id: number): Promise<void> {
  return api<void>(`/api/auth/devices/${id}`, { method: 'DELETE' })
}
export function forgetAllDevices(): Promise<void> {
  return api<void>('/api/auth/devices/forget-all', { method: 'POST' })
}

// Запрос, после которого сервер завершает все прежние сессии и отдает этой
// новый токен. Пока ответа нет, 401 на параллельные запросы ждут его.
async function rotateToken<T extends { access_token: string }>(path: string, body: unknown): Promise<T> {
  const token = getToken()
  const request = api<T>(path, { method: 'POST', body: JSON.stringify(body) }).then((reply) => {
    checkSession(token)
    setToken(reply.access_token)
    return reply
  })
  // Ожидающим 401 важен только момент завершения: ошибку получит вызывающий.
  const done = request.then(
    () => {},
    () => {},
  )
  tokenRotation = { token, done }
  localStorage.setItem(ROTATION_KEY, String(Date.now()))
  try {
    return await request
  } finally {
    if (tokenRotation?.done === done) tokenRotation = null
    localStorage.removeItem(ROTATION_KEY)
  }
}

// Смена пароля: возвращает новый токен (старые инвалидируются на бэкенде).
// При включенной 2FA нужен и код: без него сервер отвечает 400 «otp_required».
export async function changePassword(
  current_password: string,
  new_password: string,
  otp?: string,
): Promise<void> {
  await rotateToken<{ access_token: string }>(
    '/api/auth/password',
    otp ? { current_password, new_password, otp } : { current_password, new_password },
  )
}

// Обменять пароль и код на подтверждение. Дальше его шлют запросы через elevated().
export async function elevate(password: string, otp?: string, signal?: AbortSignal): Promise<void> {
  const session = getToken()
  const reply = await api<{ elevation_token: string; expires_in: number }>('/api/auth/step-up', {
    method: 'POST',
    body: JSON.stringify(otp ? { password, otp } : { password }),
    signal,
  })
  checkSession(session)
  elevation = { token: reply.elevation_token, session, until: Date.now() + reply.expires_in * 1000 }
}

// Действует ли подтверждение и проживет ли еще leftMs.
export function isElevated(leftMs = 0): boolean {
  return !!elevation && elevation.session === getToken() && elevation.until - leftMs > Date.now()
}

// Запрос, который выпускает машину в сеть или может расширить доступ. Без
// действующего подтверждения сервер отвечает на расширение 400 «stepup_required»,
// и окно пароля открывает useStepUp (StepUpModal.tsx). Остальные запросы
// заголовок не получают.
async function elevated<T>(path: string, options: RequestInit): Promise<T> {
  if (!elevation || !isElevated()) return api<T>(path, options)
  const used = elevation
  try {
    return await api<T>(path, { ...options, headers: { [ELEVATION_HEADER]: used.token } })
  } catch (err) {
    // сервер его больше не принимает - забываем, чтобы окно спросило заново
    if (err instanceof ApiError && err.message === 'stepup_required' && elevation === used) elevation = null
    throw err
  }
}

export type PanelConfig = {
  panel_ip: string
  headscale_server_url: string
  headscale_configured: boolean
}

export function getConfig(): Promise<PanelConfig> {
  return api<PanelConfig>('/api/config')
}

type PanelBranding = { company_name: string }

export function getBranding(signal: AbortSignal): Promise<PanelBranding> {
  return api<PanelBranding>('/api/branding', { signal })
}

export function setBranding(companyName: string): Promise<PanelBranding> {
  return api<PanelBranding>('/api/branding', {
    method: 'PUT',
    body: JSON.stringify({ company_name: companyName }),
  })
}

export type Health = {
  status: string
  db: string
  headscale: string
  version: string
}

// --- Ноды ---

export type Node = {
  id: string
  name: string
  hostname: string
  ip_addresses: string[]
  online: boolean
  last_seen: string | null
  expiry: string | null
  key_expired: boolean
  forced_tags: string[]
  tags: string[]
  created_at: string | null
  // сообщил о себе клиент Tailscale; могут быть пустыми (API headscale их не отдаёт)
  client_version: string
  os: string
  arch: string
  container: boolean
  endpoint: string
  country: string
  direct_ok: boolean
  available_routes: string[]
  approved_routes: string[]
  subnet_routes: string[]
  is_exit_node: boolean
  advertises_exit_node: boolean
  description: string
  kind: 'server' | 'device'
  admin: boolean
  muted: boolean
  hidden: boolean  // убрана из списка до лучших времён: не считается и не алертит
  exit_gateway: boolean  // сервер — шлюз выхода в интернет (exit-нода с уникальным тегом)
  exit_via: string[]     // устройство: id серверов-шлюзов, через которые ему разрешён выход
  force_exit: string     // id шлюза: весь трафик этой ноды принудительно через него (exit-node)
  group: string      // группировка списков: организация…
  subgroup: string   // …и проект внутри неё
  // id раньше принадлежал другой машине: настройки за ним - прежней, правки
  // ждут «Принять машину» (acceptNodes)
  reused?: boolean
  // агент ноды обрывает соединения, на которые больше нет правил
  cuts_sessions?: boolean
}

export function listNodes(): Promise<Node[]> {
  return api<Node[]>('/api/nodes')
}

// Принять машины на id, которые раньше принадлежали другим: настройки прежних
// машин снимаются. Доступ это только сужает, поэтому без пароля.
export function acceptNodes(ids: string[]): Promise<{ accepted: string[] }> {
  return api<{ accepted: string[] }>('/api/nodes/accept', {
    method: 'POST',
    body: JSON.stringify({ ids }),
  })
}

// Ноды, которые пропали разом: панель держит их настройки, пока администратор не
// решит, сбой это или удаление.
export type GoneNode = { id: string; name: string; since: string | null }

export function listGoneNodes(): Promise<GoneNode[]> {
  return api<GoneNode[]>('/api/nodes/gone')
}

// Начатое переподключение: прежняя запись ноды удалена, машина еще не вернулась.
export type Reconnecting = {
  id: string  // прежний id: по нему выдают новый скрипт
  name: string
  key_id: string
  until: string  // срок ссылки; настройки ноды панель хранит еще сутки
}

export function dropReconnecting(id: string): Promise<void> {
  return api<void>(`/api/nodes/reconnecting/${encodeURIComponent(id)}`, { method: 'DELETE' })
}

export function listReconnecting(): Promise<Reconnecting[]> {
  return api<Reconnecting[]>('/api/nodes/reconnecting')
}

export function forgetGoneNodes(ids: string[]): Promise<{ forgotten: string[] }> {
  return api<{ forgotten: string[] }>('/api/nodes/gone/forget', {
    method: 'POST',
    body: JSON.stringify({ ids }),
  })
}

export function renameNode(id: string, name: string): Promise<Node> {
  return elevated<Node>(`/api/nodes/${id}/rename`, {
    method: 'POST',
    body: JSON.stringify({ name }),
  })
}

// base - роли, какими их видело окно: сервер переносит на нынешние только правку,
// и роль, измененная тем временем в другой вкладке, не затирается.
export function setNodeTags(id: string, tags: string[], base: string[]): Promise<Node> {
  return elevated<Node>(`/api/nodes/${id}/tags`, {
    method: 'POST',
    body: JSON.stringify({ tags, base }),
  })
}

export function setNodeMeta(
  id: string,
  meta: {
    description?: string
    kind?: '' | 'server' | 'device'
    admin?: boolean
    muted?: boolean
    hidden?: boolean
    exit_gateway?: boolean
    exit_via?: string[]
    exit_via_base?: string[]
    force_exit?: string
    group?: string
    subgroup?: string
  },
): Promise<Node> {
  return elevated<Node>(`/api/nodes/${id}/meta`, {
    method: 'POST',
    body: JSON.stringify(meta),
  })
}

// серверная сторона выбора выхода: каким устройствам разрешён выход через этот
// шлюз (обратная проекция device.exit_via — та же связь, редактируется с двух сторон)
export function setExitClients(id: string, devices: string[], base: string[]): Promise<Node> {
  return elevated<Node>(`/api/nodes/${id}/exit-clients`, {
    method: 'POST',
    body: JSON.stringify({ devices, base }),
  })
}

export function expireNode(id: string): Promise<Node> {
  return api<Node>(`/api/nodes/${id}/expire`, { method: 'POST' })
}

export function setNodeRoutes(id: string, routes: string[], base: string[]): Promise<Node> {
  return elevated<Node>(`/api/nodes/${id}/routes`, {
    method: 'POST',
    body: JSON.stringify({ routes, base }),
  })
}

export function deleteNode(id: string): Promise<void> {
  return api<void>(`/api/nodes/${id}`, { method: 'DELETE' })
}

// --- ACL-политика ---

export type Policy = {
  policy: string
  updated_at: string | null
  exists: boolean
}

export function getPolicy(): Promise<Policy> {
  return api<Policy>('/api/policy')
}

// --- визуальный конструктор ACL ---

export type AclSelector = {
  // internet = выход в интернет через exit-node (autogroup:internet);
  // cidr = конкретный IP/подсеть (value = «8.8.8.8» или «10.0.0.0/8»)
  kind: 'any' | 'node' | 'tag' | 'servers' | 'internet' | 'cidr'
  value: string
}
export type AclRule = {
  src: AclSelector
  dst: AclSelector
  ports: string
  // срок (ISO 8601, пусто - бессрочно), заметка и дата выдачи (ставит сервер)
  expires_at?: string
  note?: string
  created_at?: string
}
export type AclRules = { rules: AclRule[]; generated: string; revision: string }

export function getPolicyRules(): Promise<AclRules> {
  return api<AclRules>('/api/policy/rules')
}

export function putPolicyRules(rules: AclRule[], revision: string): Promise<AclRules> {
  return elevated<AclRules>('/api/policy/rules', {
    method: 'PUT',
    body: JSON.stringify({ rules, revision }),
  })
}

// --- проверка доступа: дойдет ли нода до цели и по какому правилу ---

export type AccessCheckHint = { code: string; name: string }
export type AccessCheck = {
  verdict: 'ok' | 'blocked' | 'direct'
  rules: {
    origin: 'rule' | 'admin' | 'direction'
    src: AclSelector
    dst: AclSelector
    ports: string
    expires_at: string
    note: string
    covers: boolean
  }[]
  problems: AccessCheckHint[]
  notes: AccessCheckHint[]
  via: string
  dst_name: string
}

export function checkAccess(body: {
  src: string
  dst_node: string
  dst_ip: string
  port: number | null
}): Promise<AccessCheck> {
  return api<AccessCheck>('/api/policy/check', { method: 'POST', body: JSON.stringify(body) })
}

// --- агент ноды: маршруты/exit задаются в панели, нода применяет сама ---
export type AgentCfg = {
  routes: string[]
  exit_node: boolean
  token: string
  installed: boolean
  last_poll: string | null
  // по токену ходят, но состояние не применяют: старый агент или чужой доступ
  polling_only: boolean
  setup_oneline: string
  remove_oneline: string
  // агент свежий (его скрипт той же версии, что отдаёт панель); false — он от
  // прошлого релиза и новых возможностей просто не понимает
  script_current: boolean
  // когда выдан токен; срока жизни у него нет намеренно — истёкший сам по
  // себе погасил бы агента на рабочей ноде без всякого повода
  token_at: string | null
}
export function getAgent(nodeId: string): Promise<AgentCfg> {
  return api<AgentCfg>(`/api/agent/${nodeId}`)
}
// Команды установки и удаления агента. В них бессрочный токен ноды, поэтому
// сервер отдает их только после пароля; getAgent их не содержит.
export function getAgentSetup(nodeId: string): Promise<AgentCfg> {
  return elevated<AgentCfg>(`/api/agent/${nodeId}/setup`, { method: 'POST' })
}
// Выдать ноде новый токен агента: старый перестаёт работать сразу,
// агента на ноде надо поставить заново командой из ответа.
export function reissueAgentToken(nodeId: string): Promise<AgentCfg> {
  return elevated<AgentCfg>(`/api/agent/${nodeId}/reissue`, { method: 'POST' })
}
// Заказать ноде обновление агента до текущего подписанного релиза. Нода поставит
// его, только если подпись сойдётся с ключом, вшитым при установке.
export function updateAgent(nodeId: string): Promise<AgentCfg> {
  return api<AgentCfg>(`/api/agent/${nodeId}/update`, { method: 'POST' })
}

export type OutdatedAgents = { count: number; nodes: string[]; signed: boolean }
// Сколько нод сидит на агенте прошлого релиза (и подписан ли нынешний скрипт).
export function getOutdatedAgents(): Promise<OutdatedAgents> {
  return api<OutdatedAgents>('/api/agent/outdated')
}
// Заказать обновление всем таким нодам сразу: по карточке на ноду - занятие,
// которое просто не доделывают.
export function updateOutdatedAgents(): Promise<OutdatedAgents> {
  return api<OutdatedAgents>('/api/agent/update-outdated', { method: 'POST' })
}

export function setAgent(
  nodeId: string,
  routes: string[],
  exit_node: boolean,
  base: { routes: string[]; exit_node: boolean },
): Promise<AgentCfg> {
  return elevated<AgentCfg>(`/api/agent/${nodeId}`, {
    method: 'PUT',
    // base - какими их видело окно: сервер переносит на нынешние только правку
    body: JSON.stringify({ routes, exit_node, base: base.routes, exit_base: base.exit_node }),
  })
}

// --- Маршрутизация: направления «кто → куда → через какую ноду» ---

export type Direction = {
  id: string
  // кто ходит: конкретные ноды (src) либо группа целиком, которая раскрывается
  // на стороне панели — новая нода подхватится сама
  src_kind: 'node' | 'devices' | 'servers'
  src: string[]
  full: boolean // УСТАРЕЛО: subnet-туннель убран, у старых записей true — показываем «устарело»
  dst: string // домен / IP / подсеть — то, что ввёл админ
  via: string // id ноды-выхода
  ports: string
  ips: string[] // во что резолвится dst сейчас
  resolved_at: string | null
  error: string // резолв не удался (адреса при этом остались прежними)
  active: boolean // нода-выход реально раздаёт маршрут
  via_agent: boolean // на ноде-выходе стоит агент
}

export function getDirections(): Promise<{ directions: Direction[] }> {
  return api<{ directions: Direction[] }>('/api/routing')
}

export function addDirection(
  src_kind: 'node' | 'devices' | 'servers',
  src: string[],
  dst: string,
  via: string,
  ports: string,
): Promise<Direction> {
  return elevated<Direction>('/api/routing', {
    method: 'POST',
    body: JSON.stringify({ src_kind, src, dst, via, ports }),
  })
}

export function delDirection(id: string): Promise<void> {
  return api<void>(`/api/routing/${id}`, { method: 'DELETE' })
}

// Перерезолвить адреса прямо сейчас — если сайт переехал и чинить надо сразу.
// confirmed=false - без подтверждения, даже если оно действует: смена адреса
// на внутренний тогда всегда доходит до человека, а не принимается молча.
export function refreshDirections(confirmed = false): Promise<{ directions: Direction[] }> {
  type Out = { directions: Direction[] }
  return confirmed
    ? elevated<Out>('/api/routing/refresh', { method: 'POST' })
    : api<Out>('/api/routing/refresh', { method: 'POST' })
}

export type ResolvedHost = { host: string; ips: string[]; note: string }

// Резолвит домен «сайта» в IP (ACL умеет только IP, не URL). IP/подсеть → как есть.
export function resolveHost(host: string, signal?: AbortSignal): Promise<ResolvedHost> {
  return api<ResolvedHost>('/api/policy/resolve-host', {
    method: 'POST',
    body: JSON.stringify({ host }),
    signal,
  })
}

// --- API-ключи headscale + инфо DNS/DERP ---

export type ApiKey = {
  id: string
  prefix: string
  expiration: string | null
  created_at: string | null
  last_seen: string | null
  is_panel: boolean
}

export type ApiKeyCreated = {
  api_key: string
  prefix: string
  expiration: string | null
}

export type HsInfo = {
  server_url: string
  dns: {
    magic_dns: boolean
    base_domain: string
    nameservers: string[]
    search_domains: string[]
    override_local_dns: boolean
    split_repair_required: boolean
    revision?: string
    // зоны DNS, которые перехватывают имена за пределами сети
    wide_zones?: string[]
  }
  derp: { embedded: boolean; urls: string[]; auto_update: boolean }
  ipv4_prefix: string
  allocation: string
  restart_pending: boolean
}

export function listApiKeys(): Promise<ApiKey[]> {
  return api<ApiKey[]>('/api/apikeys')
}

// Нужен текущий пароль, при включенной 2FA и код (иначе 400 «otp_required»).
export function createApiKey(
  expiration_days: number,
  password: string,
  otp?: string,
): Promise<ApiKeyCreated> {
  return api<ApiKeyCreated>('/api/apikeys', {
    method: 'POST',
    body: JSON.stringify(otp ? { expiration_days, password, otp } : { expiration_days, password }),
  })
}

export function expireApiKey(prefix: string): Promise<void> {
  return api<void>('/api/apikeys/expire', {
    method: 'POST',
    body: JSON.stringify({ prefix }),
  })
}

export function getHsInfo(signal?: AbortSignal): Promise<HsInfo> {
  return api<HsInfo>('/api/hs-info', { signal })
}

export function setHsDns(dns: {
  magic_dns: boolean
  base_domain: string
  nameservers: string[]
  override_local_dns: boolean
  revision?: string
}): Promise<HsInfo> {
  return elevated<HsInfo>('/api/hs-info/dns', {
    method: 'PUT',
    body: JSON.stringify(dns),
  })
}

// Имена внутри сети (headscale extra_records): имя → адрес в меше. Публичный
// DNS не меняется — записи получают только ноды меша.
export type DnsRecord = {
  name: string
  node_id: string
  node_name: string
  ip: string
  // выключенное имя не раздаётся нодам: внутри сети оно ведёт туда же, куда снаружи
  enabled: boolean
  // сертификат для этого имени (выпускает панель, ключ генерится на ноде)
  cert: boolean
  cert_status: string // ok | issuing | error | no_agent | ''
  cert_until: string
  cert_error: string
  addresses: string[]
  note: string
  // ноды, которые получают имя (DNS из меша), но правила до цели у них нет
  unreachable: { id: string; name: string }[]
}

// корневой сертификат панели: появляется с первым именем, которому выбрана своя CA
export type CaInfo = {
  exists: boolean
  subject: string
  not_after: string
  fingerprint: string
  // отпечаток того же корня для iPhone, iPad и Mac: им нужен экземпляр с коротким списком запретов
  apple_fingerprint: string
  // домены старого корня с разрешающим списком (пусто у нынешнего)
  suffixes: string[]
  // сколько публичных доменов верхнего уровня корню запрещено
  blocked: number
  // сколько публичных доменов текущего списка корень не запрещает (пора перевыпустить)
  stale: number
  // корень только для TLS-серверов (EKU serverAuth, с 0.25.19)
  tls_only: boolean
  // команды установки сертификата на машину
  install_sh: string
  install_ps1: string
  // ставить ли корень на ноды самим (агент + скрипт подключения)
  auto: boolean
}

export function setCa(body: {
  auto: boolean
  reissue?: boolean // выпустить корень заново (обесценивает выданное)
  years?: number
}): Promise<CaInfo> {
  return elevated<CaInfo>('/api/ca', {
    method: 'PUT',
    body: JSON.stringify({ reissue: false, years: 20, ...body }),
  })
}

export type DnsRecords = {
  records: DnsRecord[]
  revision: string
  ca: CaInfo
  active: boolean
  restart_pending: boolean
}

export function getDnsRecords(): Promise<DnsRecords> {
  return api<DnsRecords>('/api/hs-info/dns-records')
}

export function setDnsRecords(
  records: {
    name: string
    node_id: string
    ip: string
    enabled: boolean
    cert: boolean
  }[],
  revision: string,
): Promise<DnsRecords> {
  return elevated<DnsRecords>('/api/hs-info/dns-records', {
    method: 'PUT',
    body: JSON.stringify({ records, revision }),
  })
}

// Корневой сертификат — файлом: его ставят на устройства, с которых ходят по
// внутренним именам. Скачиваем через fetch с токеном: обычная ссылка ушла бы без
// авторизации и вернула 401.
export async function downloadCa(apple: boolean): Promise<void> {
  const token = getToken()
  const res = await received(
    fetch(`/api/ca${apple ? '?apple=true' : ''}`, { headers: token ? { Authorization: `Bearer ${token}` } : {} }),
    false,
  )
  if (res.status === 401) await checkUnauthorized(token)
  // не текст ответа: при 500/502 от прокси в интерфейс вылезала целая
  // HTML-страница ошибки вместо сообщения
  if (!res.ok) throw new ApiError(tr('Ошибка HTTP {status}', { status: res.status }), res.status)
  const blob = await received(res.blob(), false)
  checkSession(token)
  saveBlob(blob, `noderoost-ca${apple ? '-apple' : ''}.crt`)
}

// Отдать blob браузеру файлом. Ссылка должна быть в документе (Firefox, Safari
// без нее клик игнорируют), а blob-URL отзываем не сразу: Safari/iOS начинает
// читать его уже после click(), и немедленный revoke давал пустую загрузку.
function saveBlob(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = name
  document.body.appendChild(a)
  a.click()
  a.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function setHsNetwork(net: {
  ipv4_prefix: string
  allocation: string
}): Promise<HsInfo> {
  return api<HsInfo>('/api/hs-info/network', {
    method: 'PUT',
    body: JSON.stringify(net),
  })
}

// --- журнал / логи / сводка ---

export type AuditEntry = {
  ts: string | null
  username: string
  action: string
  target: string
  detail: string
}

export type HeadscaleLogs = { available: boolean; text: string; note: string }

export type Summary = {
  panel_version: string
  headscale_url: string
  headscale_ok: boolean
  magic_dns: boolean
  base_domain: string
  nameservers: string[]
  derp_embedded: boolean
  nodes_total: number
  servers: number
  devices: number
  online: number
  last_backup: string
  last_backup_at: string | null
}

export function getAudit(limit = 200): Promise<AuditEntry[]> {
  return api<AuditEntry[]>(`/api/logs/audit?limit=${limit}`)
}

// срок хранения журнала, дней; 0 - всегда
export function getAuditDays(): Promise<{ days: number }> {
  return api('/api/logs/audit/days')
}

export function setAuditDays(days: number): Promise<{ days: number }> {
  return elevated('/api/logs/audit/days', { method: 'PUT', body: JSON.stringify({ days }) })
}

export function getHeadscaleLogs(): Promise<HeadscaleLogs> {
  return api<HeadscaleLogs>('/api/logs/headscale')
}

export function getSummary(): Promise<Summary> {
  return api<Summary>('/api/logs/summary')
}

// --- метрики + алерты ---

export type HistoryPoint = { ts: string; online: number; total: number }
export type MetricsHistory = { interval_seconds: number; points: HistoryPoint[] }

export function metricsHistory(hours = 24): Promise<MetricsHistory> {
  return api<MetricsHistory>(`/api/metrics/history?hours=${hours}`)
}

export type AlertConfig = {
  telegram_token: string
  telegram_chat: string
  telegram_api: string
  webhook: string
  down_delay_minutes: number
  enabled: boolean
  // версия настроек: сохранение из окна, открытого раньше чужой правки, получит 409
  revision: string
}

export function getAlerts(signal: AbortSignal): Promise<AlertConfig> {
  return api<AlertConfig>('/api/alerts', { signal })
}

export function putAlerts(cfg: {
  telegram_token: string
  telegram_chat: string
  telegram_api: string
  webhook: string
  down_delay_minutes?: number
  revision?: string
}): Promise<AlertConfig> {
  return elevated<AlertConfig>('/api/alerts', {
    method: 'PUT',
    body: JSON.stringify(cfg),
  })
}

export function testAlerts(): Promise<{ sent: boolean; errors: string[] }> {
  return api<{ sent: boolean; errors: string[] }>('/api/alerts/test', {
    method: 'POST',
  })
}

// --- бэкапы ---

export type BackupFile = { filename: string; size: number; created: string }
export type BackupConfig = { interval_hours: number; keep: number }

export function listBackups(): Promise<BackupFile[]> {
  return api<BackupFile[]>('/api/backup/list')
}

export function runBackup(): Promise<{
  filename: string
  size: number
  problems: string[]
}> {
  return api<{ filename: string; size: number; problems: string[] }>(
    '/api/backup/run',
    { method: 'POST' },
  )
}

export function getBackupConfig(): Promise<BackupConfig> {
  return api<BackupConfig>('/api/backup/config')
}

export function putBackupConfig(cfg: BackupConfig): Promise<BackupConfig> {
  return api<BackupConfig>('/api/backup/config', {
    method: 'PUT',
    body: JSON.stringify(cfg),
  })
}

// Скачивание бинарного архива: POST с паролем (и кодом 2FA) → blob → <a download>.
// Архив дает доступ ко всей сети, одного токена сессии сервер для него не принимает.
export async function downloadBackup(
  name: string,
  password: string,
  otp?: string,
  signal?: AbortSignal,
): Promise<void> {
  const token = getToken()
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (token) headers['Authorization'] = `Bearer ${token}`
  const res = await received(
    fetch(`/api/backup/file/${encodeURIComponent(name)}`, {
      method: 'POST',
      headers,
      body: JSON.stringify(otp ? { password, otp } : { password }),
      signal,
    }),
    false,
  )
  if (res.status === 401) await checkUnauthorized(token)
  if (!res.ok) {
    const body = await res.json().catch(() => null)
    throw new ApiError(body ? errorText(body, res.status) : tr('Не удалось скачать бэкап'), res.status)
  }
  const blob = await received(res.blob(), false)
  checkSession(token)
  if (signal?.aborted) return
  saveBlob(blob, name)
}

// --- enroll (добавление ноды) ---

export type NodeOs = 'linux' | 'windows' | 'macos' | 'android'

export const OS_TABS: { os: NodeOs; label: string }[] = [
  { os: 'linux', label: 'Linux' },
  { os: 'windows', label: 'Windows' },
  { os: 'macos', label: 'macOS' },
  { os: 'android', label: 'Android' },
]

/** Вкладка ОС по тому, что нода сообщила о себе («Ubuntu 24.04», «Windows 11»). */
export function osTab(os: string): NodeOs {
  const s = os.toLowerCase()
  if (s.includes('windows')) return 'windows'
  if (s.includes('android')) return 'android'
  if (s.includes('mac') || s.includes('darwin')) return 'macos'
  return 'linux'
}

export type EnrollResult = {
  os: string
  hostname: string
  login_server: string
  script: string
  key_id: string
  expires_at: string
  // одна команда вместо простыни: скрипт лежит по ссылке и живёт как ключ в нём
  join_cmd: string
  join_url: string
}

// Ключ подключения больше не примут. Минута запаса: нода могла успеть под конец
// срока, а панель узнаёт о ней не сразу.
export function keyExpired(key: Pick<EnrollResult, 'expires_at'>): boolean {
  return serverNow() > Date.parse(key.expires_at) + 60_000
}

export type EnrollStatus = {
  connected: boolean
  node: Node | null
  // имя, под которым машина уже стояла в сети (запись переиспользована)
  reused_from?: string | null
  // запрошенное имя занято, нода осталась под своим
  name_busy?: boolean
}

export function enrollNode(name: string, os: NodeOs, kind: Node['kind']): Promise<EnrollResult> {
  return elevated<EnrollResult>('/api/enroll', {
    method: 'POST',
    body: JSON.stringify({ name, os, kind }),
  })
}

export function enrollStatus(
  keyId: string,
  signal?: AbortSignal,
): Promise<EnrollStatus> {
  const q = new URLSearchParams({ key_id: keyId })
  return api<EnrollStatus>(`/api/enroll/status?${q.toString()}`, { signal })
}

export function reconnectNode(id: string, os: NodeOs): Promise<EnrollResult> {
  return elevated<EnrollResult>(`/api/nodes/${id}/reconnect`, {
    method: 'POST',
    body: JSON.stringify({ os }),
  })
}

// выданное приглашение, по которому еще никто не подключился
export type Invite = {
  key_id: string
  name: string
  os: string
  by: string
  created_at: string
  expires_at: string
  opened: boolean
  reconnect: boolean
  // раздел, из которого выдали; пусто - переподключение
  kind: Node['kind'] | ''
}

export function listInvites(): Promise<Invite[]> {
  return api<Invite[]>('/api/enroll/invites')
}

export function revokeInvite(keyId: string): Promise<void> {
  return api<void>(`/api/enroll/invites/${encodeURIComponent(keyId)}`, { method: 'DELETE' })
}

// --- версия клиента Tailscale ---
export type TsVersion = { current: string; env_default: string }
export type TsCheck = { ok: boolean; version: string; url: string; note: string }
export type TsLatest = { version: string; note: string }

export function getTsVersion(): Promise<TsVersion> {
  return api<TsVersion>('/api/tailscale-version')
}
export function setTsVersion(version: string): Promise<TsVersion> {
  return api<TsVersion>('/api/tailscale-version', {
    method: 'PUT',
    body: JSON.stringify({ version }),
  })
}
export function tsLatest(): Promise<TsLatest> {
  return api<TsLatest>('/api/tailscale-version/latest')
}
export function tsCheck(version: string): Promise<TsCheck> {
  return api<TsCheck>(`/api/tailscale-version/check?version=${encodeURIComponent(version)}`)
}

// --- локальный мирор бинарей Tailscale ---
export type TsMirrorFile = {
  name: string
  ok: boolean
  size: number
  note: string
  // ход текущей загрузки этого файла
  loading: boolean
  done: number
  total: number
}
// running - загрузка идёт прямо сейчас; done/total в байтах по всем файлам,
// total = 0 значит, что размер неизвестен
export type TsMirror = {
  version: string
  files: TsMirrorFile[]
  running: boolean
  done: number
  total: number
}

export function getTsMirror(): Promise<TsMirror> {
  return api<TsMirror>('/api/tailscale-version/mirror')
}
export function downloadTsMirror(): Promise<TsMirror> {
  return api<TsMirror>('/api/tailscale-version/mirror', { method: 'POST' })
}

export type TwoFAStatus = { enabled: boolean }
export type TwoFASetup = { secret: string; otpauth_uri: string }

export function get2FA(signal: AbortSignal): Promise<TwoFAStatus> {
  return api<TwoFAStatus>('/api/auth/2fa', { signal })
}

// Пароль здесь обязателен: одного токена мало, иначе угнанная сессия привязывает
// свой второй фактор и запирает владельца панели.
export function setup2FA(password: string): Promise<TwoFASetup> {
  return api<TwoFASetup>('/api/auth/2fa/setup', {
    method: 'POST',
    body: JSON.stringify({ password }),
  })
}

// Включение и отключение 2FA завершают остальные сессии: сервер отдает этой
// новый токен, как при смене пароля.
type TwoFAChange = TwoFAStatus & { access_token: string }

export async function enable2FA(otp: string, password: string): Promise<TwoFAStatus> {
  const { enabled } = await rotateToken<TwoFAChange>('/api/auth/2fa/enable', { otp, password })
  return { enabled }
}

export async function disable2FA(otp: string, password: string): Promise<TwoFAStatus> {
  const { enabled } = await rotateToken<TwoFAChange>('/api/auth/2fa/disable', { otp, password })
  return { enabled }
}

// Выход на сервере: поднимает версию токенов, то есть снятая раньше копия
// токена перестаёт работать сразу, а не через 12 часов.
export function logoutServer(signal: AbortSignal): Promise<void> {
  return api<void>('/api/auth/logout', { method: 'POST', signal })
}
