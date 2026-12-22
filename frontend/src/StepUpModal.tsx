import { useCallback, useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { ApiError, elevate, get2FA, isElevated } from './api'
import { useI18n } from './i18n'
import { useModalDismiss } from './useModalDismiss'

type Props = {
  title: string
  hint: string
  action: string
  // Запрос с паролем и кодом. Ошибку бросает как есть: окно разберет 401,
  // «otp_required» и неверный пароль само. signal прерывается, если окно
  // убрали во время запроса (выход, закрытие родителя): архив тогда не сохраняется.
  onConfirm: (password: string, otp: string | undefined, signal: AbortSignal) => Promise<void>
  onClose: () => void
  onUnauthorized: () => void
}

// Подтверждение паролем (и кодом 2FA, если она включена) перед выдачей того, что
// дает доступ без входа в панель (архив бэкапа, API-ключ headscale), выпускает
// машину в сеть (ключ подключения) или расширяет доступ (правило, флаг «админ»).
export function StepUpModal({ title, hint, action, onConfirm, onClose, onUnauthorized }: Props) {
  const { t } = useI18n()
  const titleId = useId()
  // Пока запрос идет, окно не закрывается: иначе архив все равно скачается,
  // а созданный API-ключ никто не увидит.
  const busyRef = useRef(false)
  const abortRef = useRef<AbortController | null>(null)
  const close = () => {
    if (!busyRef.current) onClose()
  }
  const dismiss = useModalDismiss(close)
  const [password, setPassword] = useState('')
  const [needOtp, setNeedOtp] = useState(false)
  const [otp, setOtp] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // поле кода появилось после ответа сервера - фокус в него
  const [otpPrompted, setOtpPrompted] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    get2FA(controller.signal)
      .then((s) => {
        if (!controller.signal.aborted && s.enabled) setNeedOtp(true)
      })
      .catch(() => {
        // статус не узнали - поле кода откроет ответ сервера «otp_required»
      })
    return () => controller.abort()
  }, [])
  useEffect(() => () => abortRef.current?.abort(), [])

  // Приложения показывают код группами («123 456»).
  const code = otp.replace(/\s+/g, '')

  const canSubmit = !!password && (!needOtp || !!code) && !busy

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!canSubmit) return
    const controller = new AbortController()
    abortRef.current = controller
    busyRef.current = true
    setBusy(true)
    setError(null)
    try {
      await onConfirm(password, needOtp ? code : undefined, controller.signal)
      if (controller.signal.aborted) return
      busyRef.current = false
      onClose()
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized()
        return
      }
      if (controller.signal.aborted) return
      if (err instanceof ApiError && err.status === 400 && err.message === 'otp_required') {
        setNeedOtp(true)
        setOtpPrompted(true)
        setError(t('Введите код из приложения-аутентификатора'))
        return
      }
      // Код одноразовый: после отказа нужен новый.
      setOtp('')
      // Отказы сервера приходят по-русски, в английском интерфейсе переводим
      // известные: «Неверный текущий пароль», «Неверный код», «Файл не найден»,
      // «Слишком много неверных попыток — подождите немного.»,
      // «Слишком много неверных кодов 2FA — подождите несколько минут»,
      // «Код уже использован — дождитесь следующего».
      setError(err instanceof Error ? t(err.message) : t('Ошибка'))
    } finally {
      busyRef.current = false
      setBusy(false)
    }
  }

  return (
    <div className="modal-backdrop" onClick={dismiss}>
      <form
        className="card modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(e) => e.stopPropagation()}
        onSubmit={submit}
      >
        <div className="clients-head">
          <h3 id={titleId}>{title}</h3>
          <button type="button" className="ghost" onClick={close} disabled={busy}>
            {t('Закрыть')}
          </button>
        </div>
        <p className="muted small">{hint}</p>
        <label className="field">
          <span>{t('Текущий пароль')}</span>
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="current-password"
            maxLength={128}
            autoFocus
          />
        </label>
        {needOtp && (
          <label className="field">
            <span>{t('Код из приложения (2FA)')}</span>
            <input
              value={otp}
              onChange={(e) => setOtp(e.target.value)}
              inputMode="numeric"
              autoComplete="one-time-code"
              placeholder="123456"
              maxLength={16}
              autoFocus={otpPrompted}
            />
          </label>
        )}
        {error && (
          <p className="form-error" role="alert">
            {error}
          </p>
        )}
        <div className="modal-actions">
          <button type="button" className="ghost" onClick={close} disabled={busy}>
            {t('Отмена')}
          </button>
          <button type="submit" disabled={!canSubmit}>
            {busy ? '…' : action}
          </button>
        </div>
      </form>
    </div>
  )
}

// Окно подтверждения закрыли без выполнения: вызывающему показывать нечего.
export class StepUpCancelled extends Error {
  constructor() {
    super('step-up cancelled')
    this.name = 'StepUpCancelled'
  }
}

function isStepUpRequired(err: unknown): boolean {
  return err instanceof ApiError && err.status === 400 && err.message === 'stepup_required'
}

type StepUpTexts = { title: string; hint: string; action: string }

// Тексты окна перед показом команды агента: ее открывают из четырех мест.
export function agentSetupTexts(t: (s: string) => string): StepUpTexts {
  return {
    title: t('Команда для агента'),
    hint: t('В команде бессрочный токен агента этой ноды. Подтвердите паролем.'),
    action: t('Показать'),
  }
}

type PendingStepUp = StepUpTexts & { finish: (done: boolean) => void }

// Подтверждение операций, которые расширяют доступ. Пароль и код спрашиваются один
// раз: сервер выдает подтверждение на 5 минут (api.ts, elevate), и следующие
// запросы, в том числе повтор после ошибки, идут с ним.
//
// run(тексты, request) выполняет запрос, а на отказ «stepup_required» открывает
// окно и повторяет его. Окно закрывается до повтора, поэтому ошибку самой операции
// показывает вызывающий, как у обычного запроса.
// ensure(тексты) спрашивает заранее - когда сохранение состоит из нескольких
// запросов и отмена на втором оставила бы первый выполненным.
// Отмена окна - StepUpCancelled. Окно (modal) рендерит вызывающий.
export function useStepUp(onUnauthorized: () => void): {
  run: <T>(texts: StepUpTexts, request: () => Promise<T>) => Promise<T>
  ensure: (texts: StepUpTexts) => Promise<void>
  modal: ReactNode
} {
  const [pending, setPending] = useState<PendingStepUp | null>(null)
  const current = useRef<PendingStepUp | null>(null)
  const confirmed = useRef(false)

  const ask = useCallback(
    (texts: StepUpTexts) =>
      new Promise<void>((resolve, reject) => {
        const entry: PendingStepUp = {
          ...texts,
          finish: (done) => {
            if (current.current !== entry) return
            current.current = null
            setPending(null)
            if (done) resolve()
            else reject(new StepUpCancelled())
          },
        }
        current.current?.finish(false)
        current.current = entry
        confirmed.current = false
        setPending(entry)
      }),
    [],
  )

  const run = useCallback(
    async <T,>(texts: StepUpTexts, request: () => Promise<T>): Promise<T> => {
      for (;;) {
        try {
          return await request()
        } catch (err) {
          if (!isStepUpRequired(err)) throw err
        }
        await ask(texts)
      }
    },
    [ask],
  )

  const ensure = useCallback(
    async (texts: StepUpTexts) => {
      // запас в минуту - чтобы подтверждение не истекло посреди сохранения
      if (!isElevated(60_000)) await ask(texts)
    },
    [ask],
  )

  // Окно убрали вместе с родителем: ожидающий вызов не должен висеть вечно.
  useEffect(() => () => current.current?.finish(false), [])

  const modal = pending && (
    <StepUpModal
      title={pending.title}
      hint={pending.hint}
      action={pending.action}
      onConfirm={async (password, otp, signal) => {
        await elevate(password, otp, signal)
        confirmed.current = true
      }}
      onClose={() => pending.finish(confirmed.current)}
      onUnauthorized={() => {
        pending.finish(false)
        onUnauthorized()
      }}
    />
  )
  return { run, ensure, modal }
}
