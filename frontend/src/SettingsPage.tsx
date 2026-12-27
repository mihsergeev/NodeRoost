import { useCallback, useEffect, useEffectEvent, useRef, useState, type FormEvent } from 'react'
import {
  ApiError,
  api,
  listNodes,
  type Node,
  createApiKey,
  expireApiKey,
  getHsInfo,
  getToken,
  getTsMirror,
  getTsVersion,
  listApiKeys,
  setBranding,
  setHsNetwork,
  setTsVersion,
  tsCheck,
  tsLatest,
  isNoAnswer,
  serverNow,
  type ApiKey,
  type ApiKeyCreated,
  type HsInfo,
  type TsMirror,
} from './api'
import { useI18n } from './i18n'
import { StepUpModal } from './StepUpModal'
import { setUnsaved } from './unsaved'
import { useHeadscaleRestart } from './useHeadscaleRestart'

function fmtDate(iso: string | null, lang: string): string {
  return iso ? new Date(iso).toLocaleDateString(lang) : '—'
}

function fmtBytes(n: number, t: (s: string, p?: Record<string, string | number>) => string): string {
  if (n <= 0) return '0'
  if (n < 1024 * 1024) return t('{n} КБ', { n: (n / 1024).toFixed(0) })
  return t('{n} МБ', { n: (n / 1024 / 1024).toFixed(1) })
}

// Разбор IPv4-CIDR → сколько адресов и границы диапазона (для подсказки).
function cidrInfo(cidr: string): { count: number; first: string; last: string } | null {
  const m = cidr.trim().match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\/(\d{1,2})$/)
  if (!m) return null
  const octets = [m[1], m[2], m[3], m[4]].map(Number)
  const p = Number(m[5])
  if (p > 32 || octets.some((o) => o > 255)) return null
  const base = ((octets[0] << 24) | (octets[1] << 16) | (octets[2] << 8) | octets[3]) >>> 0
  const mask = p === 0 ? 0 : (0xffffffff << (32 - p)) >>> 0
  const net = (base & mask) >>> 0
  const size = 2 ** (32 - p)
  const last = (net + size - 1) >>> 0
  const toIp = (n: number) => [24, 16, 8, 0].map((s) => (n >>> s) & 255).join('.')
  return { count: size, first: toIp(net), last: toIp(last) }
}

// Сколько неудачных опросов статуса мирора подряд терпим, прежде чем показать ошибку.
const MIRROR_MAX_FAILS = 5

const CIDR_EXAMPLES = ['100.64.0.0/10', '100.80.0.0/12', '100.100.0.0/16', '100.64.7.0/24']

// Доля в процентах, без дробей и без выхода за 100: длина ответа иногда врёт.
function pct(done: number, total: number): number {
  if (!total) return 0
  return Math.min(100, Math.round((done / total) * 100))
}

type SettingsPageProps = {
  companyName: string | null
  onCompanyNameChange: (name: string) => void
  onUnauthorized: () => void
}

export function SettingsPage({
  companyName,
  onCompanyNameChange,
  onUnauthorized,
}: SettingsPageProps) {
  const { t, lang } = useI18n()
  const [companyDraft, setCompanyDraft] = useState<string | null>(null)
  const [companyBusy, setCompanyBusy] = useState(false)
  const [companySaved, setCompanySaved] = useState(false)
  const [companyError, setCompanyError] = useState<string | null>(null)
  const companyInput = companyDraft ?? companyName ?? ''
  const companyDirty = companyDraft !== null && companyInput.trim() !== companyName
  const [keys, setKeys] = useState<ApiKey[] | null>(null)
  const [info, setInfo] = useState<HsInfo | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [showCreate, setShowCreate] = useState(false)
  const [confirmCreate, setConfirmCreate] = useState(false)
  const [days, setDays] = useState(90)
  const [creating, setCreating] = useState(false)
  const [newKey, setNewKey] = useState<ApiKeyCreated | null>(null)
  const [copied, setCopied] = useState(false)
  // редактор сети меша
  const [netV4, setNetV4] = useState('')
  const [netAlloc, setNetAlloc] = useState('sequential')
  const [netBusy, setNetBusy] = useState(false)
  const [netSaved, setNetSaved] = useState(false)
  const [netErr, setNetErr] = useState<string | null>(null)
  // версия клиента Tailscale
  const [tsCur, setTsCur] = useState('')
  const [tsInput, setTsInput] = useState('')
  const [tsBusy, setTsBusy] = useState(false)
  const [tsMsg, setTsMsg] = useState<string | null>(null)
  const [tsErr, setTsErr] = useState<string | null>(null)
  // Последняя версия из pkgs.tailscale.com. Тянем при открытии страницы; на
  // бэкенде ответ кэшируется на сутки, так что реальный поход наружу — раз в день.
  const [tsUpstream, setTsUpstream] = useState('')
  // Диапазон меша настраивается один раз и почти никогда не меняется, а цена
  // случайной правки высокая (рестарт headscale) — карточка закрыта на «Изменить».
  const markApplied = useCallback(() => {
    setInfo((prev) => prev && { ...prev, restart_pending: false })
  }, [])
  useHeadscaleRestart(!!info?.restart_pending && !netBusy, markApplied, onUnauthorized)
  const [netLocked, setNetLocked] = useState(true)
  // ноды нужны карточке DERP: релей важен ровно настолько, насколько ноды НЕ
  // смогли соединиться напрямую — это и показываем вместо голого конфига
  const [nodes, setNodes] = useState<Node[]>([])
  // локальный мирор бинарей
  const [mirror, setMirror] = useState<TsMirror | null>(null)
  const [mirrorBusy, setMirrorBusy] = useState(false)
  const [mirrorRefresh, setMirrorRefresh] = useState(0)
  const mirrorStatus = useRef<AbortController | null>(null)
  const mirrorPost = useRef<AbortController | null>(null)
  useEffect(() => () => mirrorPost.current?.abort(), [])
  // форма диапазона меша читается из hs-info
  function seedForms(i: HsInfo) {
    setNetV4(i.ipv4_prefix)
    setNetAlloc(i.allocation || 'sequential')
  }

  const loadKeys = useCallback(async () => {
    try {
      setKeys(await listApiKeys())
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setError(err instanceof Error ? err.message : t('Ошибка'))
    }
  }, [onUnauthorized, t])

  useEffect(() => {
    loadKeys()
  }, [loadKeys])

  useEffect(() => {
    let active = true
    listNodes()
      .then((next) => {
        if (active) setNodes(next)
      })
      .catch(() => {
        /* не смогли — просто не показываем строку про прямые соединения */
      })
    getHsInfo()
      .then((i) => {
        if (!active) return
        setInfo(i)
        seedForms(i)
      })
      .catch((err) => {
        if (active) handleInfoError(err)
      })
    getTsVersion()
      .then((v) => {
        if (!active) return
        setTsCur(v.current)
        setTsInput(v.current)
      })
      .catch(() => {})
    return () => {
      active = false
    }
  }, [])

  const handleInfoError = useEffectEvent((err: unknown) => {
    if (err instanceof ApiError && err.status === 401) onUnauthorized()
    else setNetErr(err instanceof Error ? err.message : t('Ошибка'))
  })

  async function saveCompanyName(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!companyDirty || companyBusy) return
    const token = getToken()
    setCompanyBusy(true)
    setCompanySaved(false)
    setCompanyError(null)
    try {
      const { company_name } = await setBranding(companyInput)
      if (getToken() !== token) return
      onCompanyNameChange(company_name)
      setCompanyDraft(null)
      setCompanySaved(true)
    } catch (err) {
      if (getToken() !== token) return
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else if (err instanceof ApiError && err.status === 422) {
        setCompanyError(t('Название компании должно быть одной строкой без управляющих символов'))
      } else setCompanyError(t('Не удалось сохранить название компании'))
    } finally {
      setCompanyBusy(false)
    }
  }

  const netDirty =
    !!info &&
    (netV4.trim() !== info.ipv4_prefix || netAlloc !== (info.allocation || 'sequential'))
  // ключ headscale показывают один раз: уходя, его теряют
  const leaving = companyDirty || (!netLocked && netDirty) || !!newKey
  useEffect(() => {
    setUnsaved(leaving)
    return () => setUnsaved(false)
  }, [leaving])

  async function applyNet() {
    if (
      !window.confirm(
        t(
          'Сменить диапазон меша? headscale перезапустится (~10–15 c). Существующие ноды сохранят старые IP — новый диапазон только для новых нод. Меняйте это на пустой/новой сети.',
        ),
      )
    )
      return
    setNetBusy(true)
    setNetErr(null)
    setNetSaved(false)
    try {
      const updated = await setHsNetwork({
        ipv4_prefix: netV4.trim(),
        allocation: netAlloc,
      })
      setInfo(updated)
      seedForms(updated)
      setNetLocked(true)
      setNetSaved(true)
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setNetErr(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      setNetBusy(false)
    }
  }

  useEffect(() => {
    tsLatest()
      .then((r) => setTsUpstream(r.version || ''))
      .catch(() => {
        /* не смогли узнать — просто не показываем подсказку */
      })
  }, [])

  const cmpVer = (a: string, b: string) => {
    const pa = a.split('.').map(Number)
    const pb = b.split('.').map(Number)
    for (let i = 0; i < 3; i++) if ((pa[i] || 0) !== (pb[i] || 0)) return (pa[i] || 0) - (pb[i] || 0)
    return 0
  }
  const tsOutdated = !!tsUpstream && !!tsCur && cmpVer(tsUpstream, tsCur) > 0

  const tsDirty = tsInput.trim() !== tsCur && /^\d+\.\d+\.\d+$/.test(tsInput.trim())

  async function tsFetchLatest() {
    setTsBusy(true)
    setTsErr(null)
    setTsMsg(null)
    try {
      const r = await tsLatest()
      if (r.version) {
        setTsInput(r.version)
        setTsMsg(t('Последняя официальная: {v}', { v: r.version }))
      } else setTsErr((r.note && t(r.note)) || t('Не удалось получить версию'))
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setTsErr(err instanceof Error ? err.message : t('Не удалось получить версию'))
    } finally {
      setTsBusy(false)
    }
  }

  async function tsDoCheck() {
    const v = tsInput.trim()
    setTsBusy(true)
    setTsErr(null)
    setTsMsg(null)
    try {
      const r = await tsCheck(v)
      if (r.ok) setTsMsg(t('Версия {v} доступна для скачивания ✓', { v }))
      else setTsErr((r.note && t(r.note)) || t('Версия недоступна'))
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setTsErr(err instanceof Error ? err.message : t('Версия недоступна'))
    } finally {
      setTsBusy(false)
    }
  }

  async function tsApply() {
    const v = tsInput.trim()
    setTsBusy(true)
    setTsErr(null)
    setTsMsg(null)
    try {
      const check = await tsCheck(v)
      if (!check.ok) {
        setTsErr((check.note && t(check.note)) || t('Версия недоступна — сначала проверьте'))
        return
      }
      const r = await setTsVersion(v)
      setTsCur(r.current)
      setTsInput(r.current)
      setTsMsg(t('Сохранено. Новые ноды будут ставить {v}.', { v: r.current }))
      // версия сменилась — статус мирора для новой версии другой
      getTsMirror().then(setMirror).catch(() => {})
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setTsErr(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      setTsBusy(false)
    }
  }

  // Опрос продолжается и после повторного открытия страницы во время загрузки.
  useEffect(() => {
    if (mirror?.running === false) return
    const wasRunning = mirror?.running === true
    let active = true
    let timer: number | undefined
    let controller: AbortController | null = null
    // Подряд неудачные опросы: при постоянной ошибке (панель недоступна, 5xx)
    // опрос шел раз в секунду бесконечно. Теперь пауза растет 1 → 2 → 4 → 8 с,
    // а после MIRROR_MAX_FAILS подряд опрос останавливается и показывает ошибку.
    // Возобновит его новая загрузка в мирор или повторное открытие страницы.
    let failures = 0

    async function poll() {
      controller = new AbortController()
      mirrorStatus.current = controller
      try {
        const r = await api<TsMirror>('/api/tailscale-version/mirror', {
          signal: controller.signal,
        })
        if (!active || controller.signal.aborted) return
        failures = 0
        setMirror(r)
        if (!r.running) {
          if (wasRunning) {
            const bad = r.files.filter((f) => !f.ok)
            if (bad.length) {
              setTsErr(t('Не скачались: {n}', { n: bad.map((f) => f.name).join(', ') }))
            } else {
              setTsMsg(
                t('Мирор обновлён: {n} файл|Мирор обновлён: {n} файла|Мирор обновлён: {n} файлов', {
                  n: r.files.length,
                }),
              )
            }
          }
          return
        }
      } catch (err) {
        if (!active || controller.signal.aborted) return
        if (err instanceof ApiError && err.status === 401) {
          onUnauthorized()
          return
        }
        failures += 1
        if (failures >= MIRROR_MAX_FAILS) {
          setTsErr(
            t('Не удалось получить статус мирора: {error}', {
              error: err instanceof Error ? err.message : t('Ошибка'),
            }),
          )
          return
        }
      }
      // После сетевого сбоя пробуем снова, без параллельных запросов.
      if (active) timer = window.setTimeout(poll, Math.min(1000 * 2 ** failures, 8000))
    }

    if (wasRunning) timer = window.setTimeout(poll, 1000)
    else void poll()
    return () => {
      active = false
      if (timer !== undefined) window.clearTimeout(timer)
      controller?.abort()
      if (mirrorStatus.current === controller) mirrorStatus.current = null
    }
  }, [mirror?.running, mirrorRefresh, onUnauthorized, t])

  async function mirrorDownload() {
    if (mirrorPost.current) return
    const controller = new AbortController()
    mirrorPost.current = controller
    setMirrorBusy(true)
    setTsErr(null)
    setTsMsg(null)
    try {
      const r = await api<TsMirror>('/api/tailscale-version/mirror', {
        method: 'POST',
        signal: controller.signal,
      })
      if (!controller.signal.aborted) {
        mirrorStatus.current?.abort()
        setMirror(r)
        setMirrorRefresh((value) => value + 1)
      }
    } catch (err) {
      if (controller.signal.aborted) return
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setTsErr(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      if (!controller.signal.aborted) setMirrorBusy(false)
      if (mirrorPost.current === controller) mirrorPost.current = null
    }
  }

  // Ключ создается после подтверждения паролем (окно StepUpModal): ошибки
  // запроса разбирает окно, здесь только результат.
  async function create(password: string, otp?: string) {
    setCreating(true)
    setError(null)
    try {
      setNewKey(await createApiKey(days, password, otp))
      setShowCreate(false)
      loadKeys()
    } catch (err) {
      // ответ потерялся, а ключ мог появиться: он рабочий и должен быть виден
      if (isNoAnswer(err)) loadKeys()
      throw err
    } finally {
      setCreating(false)
    }
  }

  async function expire(k: ApiKey) {
    if (
      !window.confirm(
        t('Отозвать ключ {prefix}…? Приложения с ним потеряют доступ.', {
          prefix: k.prefix,
        }),
      )
    )
      return
    try {
      await expireApiKey(k.prefix)
      loadKeys()
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else window.alert(err instanceof Error ? err.message : t('Ошибка'))
      if (isNoAnswer(err)) loadKeys() // ответ потерялся, а ключ мог быть отозван
    }
  }

  async function copyKey() {
    if (!newKey) return
    try {
      await navigator.clipboard.writeText(newKey.api_key)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch {
      /* clipboard недоступен */
    }
  }

  return (
    <>
      <div className="page-head">
        <h2>{t('Настройки')}</h2>
      </div>

      <form className="card settings-section" onSubmit={saveCompanyName}>
        <h3>
          <label htmlFor="company-name">{t('Название компании')}</label>
        </h3>
        <p className="muted small" id="company-name-hint">
          {t('Показывается в заголовке вкладки после входа. Оставьте поле пустым, чтобы вернуть NodeRoost.')}
        </p>
        <div className="field">
          <input
            id="company-name"
            aria-describedby="company-name-hint"
            value={companyInput}
            placeholder="NodeRoost"
            maxLength={80}
            disabled={companyBusy}
            onChange={(event) => {
              setCompanyDraft(event.target.value)
              setCompanySaved(false)
              setCompanyError(null)
            }}
          />
        </div>
        <button type="submit" disabled={companyBusy || !companyDirty}>
          {companyBusy ? t('Сохранение…') : t('Сохранить')}
        </button>
        {companyError && (
          <p className="form-error" role="alert">{companyError}</p>
        )}
        {companySaved && (
          <p className="form-ok" role="status">{t('Сохранено.')}</p>
        )}
      </form>

      {/* --- API-ключи --- */}
      <div className="card settings-section">
        <div className="clients-head">
          <h3>{t('API-ключи headscale')}</h3>
          <button
            onClick={() => {
              setShowCreate((v) => !v)
              setNewKey(null)
            }}
          >
            {t('Создать ключ')}
          </button>
        </div>
        <p className="muted small">
          {t(
            'Ключи доступа к управляющему API headscale (их использует эта панель и сторонние клиенты).',
          )}
        </p>

        {showCreate && (
          <div className="apikey-create">
            <label className="field-inline">
              <span>{t('Срок действия')}</span>
              <select
                className="select"
                value={days}
                onChange={(e) => setDays(Number(e.target.value))}
              >
                <option value={30}>30 {t('дн')}</option>
                <option value={90}>90 {t('дн')}</option>
                <option value={365}>365 {t('дн')}</option>
                <option value={3650}>10 {t('лет')}</option>
              </select>
            </label>
            <button onClick={() => setConfirmCreate(true)} disabled={creating}>
              {creating ? t('Создание…') : t('Создать')}
            </button>
          </div>
        )}

        {confirmCreate && (
          <StepUpModal
            title={t('Новый API-ключ')}
            hint={t('Ключ дает полный доступ к API headscale в обход панели. Подтвердите паролем.')}
            action={t('Создать')}
            onConfirm={create}
            onClose={() => setConfirmCreate(false)}
            onUnauthorized={onUnauthorized}
          />
        )}

        {newKey && (
          <div className="apikey-box">
            <p className="form-ok small">
              {t('Ключ создан — скопируйте сейчас, снова он не покажется:')}
            </p>
            <code className="apikey-value">{newKey.api_key}</code>
            <div className="enroll-actions">
              <button onClick={copyKey}>
                {copied ? t('Скопировано ✓') : t('Скопировать')}
              </button>
              <button className="ghost" onClick={() => setNewKey(null)}>
                {t('Закрыть')}
              </button>
            </div>
          </div>
        )}

        {error && <p className="form-error">{error}</p>}

        {keys === null ? (
          !error && <p className="muted">{t('загрузка…')}</p>
        ) : keys.length === 0 ? (
          <p className="muted small">{t('Ключей нет.')}</p>
        ) : (
          <div className="table-scroll">
            <table className="keys-table">
              <thead>
                <tr>
                  <th>{t('Префикс')}</th>
                  <th>{t('Создан')}</th>
                  <th>{t('Истекает')}</th>
                  <th>{t('Использован')}</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {keys.map((k) => ({ ...k, dead: !!k.expiration && Date.parse(k.expiration) <= serverNow() })).map((k) => (
                  <tr key={k.id}>
                    <td>
                      <span className="mono">{k.prefix}…</span>{' '}
                      {k.is_panel && <span className="pill-ok">{t('панель')}</span>}
                      {k.dead && <span className="pill-muted">{t('не действует')}</span>}
                    </td>
                    <td className="muted">{fmtDate(k.created_at, lang)}</td>
                    <td className="muted">{fmtDate(k.expiration, lang)}</td>
                    <td className="muted">{fmtDate(k.last_seen, lang)}</td>
                    <td>
                      {!k.is_panel && !k.dead && (
                        <button className="ghost danger" onClick={() => expire(k)}>
                          {t('Отозвать')}
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* --- версия клиента Tailscale --- */}
      <div className="card settings-section">
        <h3>{t('Версия клиента Tailscale')}</h3>
        <p className="muted small">
          {t('Свою пиновую версию ставят все enroll-скрипты — чтобы обновление официального клиента не сломало подключение. Обновляйте вручную, проверив совместимость.')}
        </p>
        <div className="ts-ver-row">
          <span className="muted small">{t('Текущая:')}</span>
          <code className="code-inline">{tsCur || '—'}</code>
          {tsOutdated && (
            <button
              className="tag-chip tag-warn tag-action"
              onClick={() => setTsInput(tsUpstream)}
              title={t('Подставить эту версию в поле')}
            >
              {t('вышла {v}', { v: tsUpstream })}
            </button>
          )}
          <input
            className="ts-ver-input"
            aria-label={t('Версия клиента Tailscale')}
            value={tsInput}
            onChange={(e) => setTsInput(e.target.value)}
            placeholder="1.98.8"
          />
          <button className="ghost small" onClick={tsFetchLatest} disabled={tsBusy}>
            {t('Из официальной')}
          </button>
          <button className="ghost small" onClick={tsDoCheck} disabled={tsBusy || !tsInput.trim()}>
            {t('Проверить')}
          </button>
          <button onClick={tsApply} disabled={tsBusy || !tsDirty}>
            {tsBusy ? t('…') : t('Применить')}
          </button>
        </div>
        {tsErr && <p className="form-error">{tsErr}</p>}
        {tsMsg && <p className="form-ok">{tsMsg}</p>}

        {/* локальный мирор бинарей — раздаётся с hs-домена (/pkgs), enroll-скрипты
            тянут отсюда, фолбэк — pkgs.tailscale.com */}
        <div className="ts-mirror">
          <div className="ts-mirror-head">
            <span className="muted small">
              {t('Локальный мирор бинарей')}
              {mirror ? <> · <code className="code-inline">{mirror.version}</code></> : null}
            </span>
            <button className="ghost small" onClick={mirrorDownload} disabled={mirrorBusy || !!mirror?.running}>
              {mirror?.running || mirrorBusy ? t('Загрузка…') : t('Загрузить в мирор')}
            </button>
          </div>
          {mirror?.running && (
            <div className="mirror-progress">
              <div className="bar">
                <i
                  className={mirror.total ? '' : 'unknown'}
                  style={mirror.total ? { width: `${pct(mirror.done, mirror.total)}%` } : undefined}
                />
              </div>
              <span className="muted small">
                {mirror.total
                  ? `${fmtBytes(mirror.done, t)} / ${fmtBytes(mirror.total, t)} · ${pct(mirror.done, mirror.total)}%`
                  : fmtBytes(mirror.done, t)}
              </span>
            </div>
          )}
          <p className="muted small">
            {t('Enroll-скрипты качают клиент с нашего сервера (hs-домен /pkgs), фолбэк — официальный pkgs.tailscale.com. Скачайте текущую версию в мирор, чтобы не зависеть от tailscale.com.')}
          </p>
          {mirror && (
            <ul className="ts-mirror-list">
              {mirror.files.map((f) => (
                <li key={f.name} className={f.loading ? 'load' : f.ok ? 'ok' : 'miss'}>
                  <span className="dot" aria-hidden>{f.loading ? '◐' : f.ok ? '●' : '○'}</span>
                  <code>{f.name}</code>
                  <span className="muted small">
                    {f.loading
                      ? f.total
                        ? `${fmtBytes(f.done, t)} / ${fmtBytes(f.total, t)}`
                        : fmtBytes(f.done, t)
                      : f.ok
                        ? fmtBytes(f.size, t)
                        : (f.note && t(f.note)) || t('нет')}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      {/* --- DNS + DERP + сеть меша --- */}
      {!info && netErr && (
        <div className="card">
          <h3>{t('Сеть меша (IP-диапазон)')}</h3>
          <p className="form-error" role="alert">{netErr}</p>
        </div>
      )}
      {info && (
        <>
        <div className="settings-grid settings-section">
          <div className="card">
            <h3>DERP</h3>
            <div className="info-row">
              <span className="muted small">{t('Встроенный DERP')}</span>
              <span>{info.derp.embedded ? t('вкл') : t('выкл')}</span>
            </div>
            <div className="info-row">
              <span className="muted small">{t('Чужие релеи')}</span>
              <span className={info.derp.urls.length ? 'mono small' : ''}>
                {info.derp.urls.join(', ') || t('нет — только свой')}
              </span>
            </div>
            <div className="info-row">
              <span className="muted small">{t('Тянуть чужую карту релеев')}</span>
              <span>{info.derp.auto_update ? t('вкл') : t('выкл')}</span>
            </div>
            {nodes.length > 0 && (
              <div className="info-row">
                <span className="muted small">{t('Ноды соединяются напрямую')}</span>
                <span>
                  {t('{n} из {total}', {
                    n: nodes.filter((n) => n.direct_ok).length,
                    total: nodes.length,
                  })}
                </span>
              </div>
            )}
            <p className="muted small settings-note">
              {t('Релей нужен только там, где ноды не смогли соединиться напрямую (NAT). Пока все ходят напрямую, он почти не используется. Чужих релеев нет и автообновление выключено намеренно: иначе подтянулась бы публичная карта Tailscale и трафик пошёл бы через сторонние серверы. Меняется в config.yaml headscale — в панели не даём, это разовая настройка всей сети.')}
            </p>
          </div>
        </div>

        <div className="card mesh-net-card">
          <div className="clients-head">
            <h3>{t('Сеть меша (IP-диапазон)')}</h3>
            {netLocked ? (
              <button className="ghost small" onClick={() => setNetLocked(false)}>
                {t('Изменить')}
              </button>
            ) : (
              <button
                className="ghost small"
                disabled={netBusy}
                onClick={() => {
                  if (info) seedForms(info)
                  setNetErr(null)
                  setNetLocked(true)
                }}
              >
                {t('Отменить')}
              </button>
            )}
          </div>
          <label className="field">
            <span>{t('IPv4-диапазон (внутри 100.64.0.0/10)')}</span>
            <input
              value={netV4}
              disabled={netLocked || netBusy}
              onChange={(e) => setNetV4(e.target.value)}
              placeholder="100.64.0.0/10"
            />
            {(() => {
              const info = cidrInfo(netV4)
              return info ? (
                <span className="muted small">
                  {t('получится: {n} адрес ({from} – {to})|получится: {n} адреса ({from} – {to})|получится: {n} адресов ({from} – {to})', {
                    count: info.count,
                    n: info.count.toLocaleString(lang),
                    from: info.first,
                    to: info.last,
                  })}
                </span>
              ) : null
            })()}
          </label>
          <div className="cidr-examples">
            <span className="muted small">{t('Примеры:')}</span>
            {CIDR_EXAMPLES.map((ex) => {
              const info = cidrInfo(ex)
              return (
                <button
                  key={ex}
                  type="button"
                  className="cidr-chip"
                  disabled={netLocked || netBusy}
                  onClick={() => setNetV4(ex)}
                  title={info ? `${info.first} – ${info.last}` : ex}
                >
                  {ex} · {info ? info.count.toLocaleString(lang) : '—'}
                </button>
              )
            })}
          </div>
          <label className="field">
            <span>{t('Распределение адресов')}</span>
            <select
              className="select"
              value={netAlloc}
              disabled={netLocked || netBusy}
              onChange={(e) => setNetAlloc(e.target.value)}
            >
              <option value="sequential">{t('последовательно (.1, .2, .3…)')}</option>
              <option value="random">{t('случайно')}</option>
            </select>
          </label>
          {netErr && <p className="form-error">{netErr}</p>}
          {((netSaved && !netDirty) || info?.restart_pending) && (
            <p className={info?.restart_pending ? 'muted small' : 'form-ok'} aria-live="polite">
              {info?.restart_pending ? t('записано, ждёт перезапуска headscale') : t('Сохранено')}
            </p>
          )}
          <div className="dns-actions">
            <button onClick={applyNet} disabled={netBusy || netLocked || !netDirty}>
              {netBusy ? t('Применение…') : t('Применить')}
            </button>
          </div>
          <p className="muted small settings-note">
            {t('IPv4 — только внутри 100.64.0.0/10 (Tailscale CGNAT). Существующие ноды сохранят старые IP; смена применяется с перезапуском headscale.')}
          </p>
        </div>
        </>
      )}
    </>
  )
}
