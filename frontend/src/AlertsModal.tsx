import { useEffect, useEffectEvent, useId, useState } from 'react'
import { ApiError, getAlerts, getToken, isNoAnswer, putAlerts, testAlerts, type AlertConfig } from './api'
import { useI18n } from './i18n'
import { StepUpCancelled, useStepUp } from './StepUpModal'
import { useModalDismiss } from './useModalDismiss'

// Сколько ждать, прежде чем сообщить о падении сервера или самой панели.
const DELAY_OPTIONS = [0, 5, 10, 15, 30, 45, 60, 120]

type Props = {
  onClose: () => void
  onUnauthorized: () => void
}

export function AlertsModal({ onClose, onUnauthorized }: Props) {
  const { t } = useI18n()
  const titleId = useId()
  const stepUp = useStepUp(onUnauthorized)
  // Любая правка алертов - с паролем; неизмененную форму сервер примет без него.
  const store = (cfg: Parameters<typeof putAlerts>[0]) =>
    stepUp.run(
      {
        title: t('Алерты'),
        hint: t('Алерты предупреждают о входах и падениях. Чтобы изменить их, подтвердите паролем.'),
        action: t('Сохранить'),
      },
      () => putAlerts(cfg).catch(async (err) => {
        // Ответ потерялся, а сервер мог сохранить: без свежей отметки следующая
        // правка получила бы «изменили в другом окне». Чужую правку не прячем.
        if (isNoAnswer(err)) {
          const now = await getAlerts(new AbortController().signal).catch(() => null)
          if (
            now &&
            now.telegram_chat === cfg.telegram_chat.trim() &&
            now.telegram_api === cfg.telegram_api.trim().replace(/\/+$/, '') &&
            now.down_delay_minutes === cfg.down_delay_minutes
          ) setRevision(now.revision)
        }
        throw err
      }),
    )
  const [token, setToken] = useState('')
  const [chat, setChat] = useState('')
  const [apiUrl, setApiUrl] = useState('')
  const [webhook, setWebhook] = useState('')
  const [delay, setDelay] = useState(0)
  const [loadState, setLoadState] = useState<'loading' | 'loaded' | 'failed'>('loading')
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  // то, что лежит на сервере: по нему видно, есть ли несохраненное
  const [stored, setStored] = useState('')
  const form = JSON.stringify([token, chat, apiUrl, webhook, delay])
  const close = () => {
    if (loadState === 'loaded' && form !== stored && !window.confirm(t('Закрыть окно? Несохраненное пропадет.'))) return
    onClose()
  }
  const dismiss = useModalDismiss(close, saving || testing)
  const [msg, setMsg] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const [revision, setRevision] = useState<string | undefined>()

  function applyConfig(c: AlertConfig) {
    setToken(c.telegram_token)
    setChat(c.telegram_chat)
    setApiUrl(c.telegram_api)
    setWebhook(c.webhook)
    setDelay(c.down_delay_minutes ?? 0)
    setRevision(c.revision)
    setStored(JSON.stringify([c.telegram_token, c.telegram_chat, c.telegram_api, c.webhook, c.down_delay_minutes ?? 0]))
  }

  function handleError(err: unknown) {
    if (err instanceof StepUpCancelled) return
    if (err instanceof ApiError && err.status === 401) onUnauthorized()
    else setError(err instanceof Error ? err.message : t('Ошибка'))
  }

  const handleLoadError = useEffectEvent(handleError)
  useEffect(() => {
    const controller = new AbortController()
    getAlerts(controller.signal)
      .then((c) => {
        if (controller.signal.aborted) return
        applyConfig(c)
        setLoadState('loaded')
      })
      .catch((err) => {
        if (controller.signal.aborted) return
        setLoadState('failed')
        handleLoadError(err)
      })
    return () => controller.abort()
  }, [])

  // «Сохранено.» относится к тому, что было до этой правки
  function edit<T>(set: (value: T) => void, value: T) {
    setMsg(null)
    set(value)
  }

  async function save() {
    setSaving(true)
    setError(null)
    setMsg(null)
    try {
      applyConfig(await store({
        telegram_token: token,
        telegram_chat: chat,
        telegram_api: apiUrl,
        webhook,
        down_delay_minutes: delay,
        revision,
      }))
      setMsg(t('Сохранено.'))
    } catch (err) {
      handleError(err)
    } finally {
      setSaving(false)
    }
  }

  async function runTest() {
    const auth = getToken()
    setTesting(true)
    setError(null)
    setMsg(null)
    try {
      // сначала сохраняем — тест идёт по текущим полям
      const config = await store({
        telegram_token: token,
        telegram_chat: chat,
        telegram_api: apiUrl,
        webhook,
        down_delay_minutes: delay,
        revision,
      })
      if (getToken() !== auth) return
      applyConfig(config)
      const r = await testAlerts()
      if (r.sent) setMsg(t('Сохранено, тестовый алерт отправлен — проверьте канал.'))
      else setError(t('Настройки сохранены, но сообщение не отправлено: {err}', { err: r.errors.map((e) => t(e)).join('; ') }))
    } catch (err) {
      handleError(err)
    } finally {
      setTesting(false)
    }
  }

  const canTest = Boolean((token && chat) || webhook)
  const delayOptions = DELAY_OPTIONS.includes(delay)
    ? DELAY_OPTIONS
    : [...DELAY_OPTIONS, delay].sort((a, b) => a - b)
  const delayLabel = (m: number) =>
    m === 0 ? t('сразу') : m % 60 === 0 ? `${m / 60} ${t('ч')}` : `${m} ${t('мин')}`
  const busy = saving || testing

  return (
    <>
    <div className="modal-backdrop" onClick={dismiss}>
      <div
        className="card modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="clients-head">
          <h3 id={titleId}>{t('Алерты')}</h3>
          <button className="ghost" onClick={close} disabled={busy}>
            {t('Закрыть')}
          </button>
        </div>
        <p className="muted small">
          {t(
            'Панель следит за нодами и шлёт уведомление, когда нода уходит в офлайн или возвращается, а также когда ключ ноды скоро истекает.',
          )}
        </p>

        {loadState === 'loading' ? (
          <p className="muted">{t('загрузка…')}</p>
        ) : loadState === 'failed' ? (
          <p className="form-error" role="alert">{error}</p>
        ) : (
          <>
            <div className="settings-group">
              <h4>Telegram</h4>
              <p className="muted small">
                {t(
                  'Создайте бота через @BotFather, вставьте его токен и chat_id (свой ID узнаете у @userinfobot).',
                )}
              </p>
              <label className="field">
                <span>{t('Токен бота')}</span>
                <input disabled={busy} value={token} onChange={(e) => edit(setToken, e.target.value)} placeholder="123456:ABC-DEF…" />
                {/* Панель отдаёт сохранённый токен только хвостом: целиком его
                    не покажет никто, включая эту форму. Оставите как есть -
                    сохранится прежний; впишете новый - заменится; очистите -
                    канал выключится. */}
                <span className="muted small">
                  {t('Сохранённый токен показывается хвостом. Оставьте как есть - останется прежний, очистите - канал выключится.')}
                </span>
              </label>
              <label className="field">
                <span>Chat ID</span>
                <input disabled={busy} value={chat} onChange={(e) => edit(setChat, e.target.value)} placeholder="123456789" />
              </label>
              <label className="field">
                <span>{t('Адрес Bot API')}</span>
                <input disabled={busy} value={apiUrl} onChange={(e) => edit(setApiUrl, e.target.value)} placeholder="https://api.telegram.org" />
                <span className="muted small">
                  {t(
                    'Пусто = api.telegram.org. Укажите зеркало/прокси, если Telegram заблокирован в регионе (напр. https://api-tg.example.com).',
                  )}
                </span>
              </label>
            </div>

            <div className="settings-group">
              <h4>{t('Вебхук')}</h4>
              <p className="muted small">
                {t('POST с JSON {"text": "…"} на URL (Slack, Mattermost, свой сервис).')}
              </p>
              <label className="field">
                <span>URL</span>
                <input disabled={busy} value={webhook} onChange={(e) => edit(setWebhook, e.target.value)} placeholder="https://…" />
                <span className="muted small">
                  {t('Сохранённый адрес показывается хвостом. Оставьте как есть - останется прежний, очистите - вебхук выключится.')}
                </span>
              </label>
            </div>

            <div className="settings-group">
              <h4>{t('Короткие сбои')}</h4>
              <label className="field">
                <span>{t('Сообщать о падении сервера или панели')}</span>
                <select
                  className="select"
                  disabled={busy}
                  value={delay}
                  onChange={(e) => edit(setDelay, Number(e.target.value))}
                >
                  {delayOptions.map((m) => (
                    <option key={m} value={m}>
                      {m === 0 ? delayLabel(m) : t('если лежит дольше {time}', { time: delayLabel(m) })}
                    </option>
                  ))}
                </select>
                <span className="muted small">
                  {t(
                    'Провалы связи короче этого времени (например, ночные работы на сети) пройдут без уведомлений. «Снова онлайн» придёт, только если перед ним было сообщение о падении. Статус в панели меняется сразу.',
                  )}
                </span>
              </label>
            </div>

            {error && <p className="form-error">{error}</p>}
            {msg && <p className="form-ok">{msg}</p>}

            <div className="modal-actions">
              <button className="ghost" onClick={runTest} disabled={busy || !canTest}>
                {testing ? t('Отправка…') : t('Сохранить и проверить')}
              </button>
              <button onClick={save} disabled={busy}>
                {saving ? t('Сохранение…') : t('Сохранить')}
              </button>
            </div>
          </>
        )}
      </div>
    </div>
    {stepUp.modal}
    </>
  )
}
