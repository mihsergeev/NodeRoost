import { useCallback, useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { ApiError, get2FA, type StepUp } from './api'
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

// Сервер просит подтверждение у операции, где пароль необязателен (например,
// правка доступов без нового правила его не требует).
export function isStepUpRequired(err: unknown): boolean {
  return err instanceof ApiError && err.status === 400 && err.message === 'stepup_required'
}

type StepUpTexts = { title: string; hint: string; action: string }
type PendingStepUp = StepUpTexts & {
  run: (stepUp: StepUp) => Promise<void>
  finish: (done: boolean) => void
}

// Подтверждение как обещание: ask(тексты, run) открывает окно, выполняет run с
// паролем и кодом и отдает его результат. Ошибки run (неверный пароль, нужен
// код) окно показывает само и ждет новой попытки. Отмена - StepUpCancelled, и
// run тогда не выполнен ни разу успешно. Окно (modal) рендерит вызывающий.
export function useStepUp(onUnauthorized: () => void): {
  ask: <T>(texts: StepUpTexts, run: (stepUp: StepUp) => Promise<T>) => Promise<T>
  modal: ReactNode
} {
  const [pending, setPending] = useState<PendingStepUp | null>(null)
  const current = useRef<PendingStepUp | null>(null)

  const ask = useCallback(
    <T,>(texts: StepUpTexts, run: (stepUp: StepUp) => Promise<T>) =>
      new Promise<T>((resolve, reject) => {
        let result: { value: T } | null = null
        const entry: PendingStepUp = {
          ...texts,
          run: async (stepUp) => {
            result = { value: await run(stepUp) }
          },
          finish: (done) => {
            if (current.current !== entry) return
            current.current = null
            setPending(null)
            if (done && result) resolve(result.value)
            else reject(new StepUpCancelled())
          },
        }
        current.current?.finish(false)
        current.current = entry
        setPending(entry)
      }),
    [],
  )

  // Окно убрали вместе с родителем: ожидающий вызов не должен висеть вечно.
  useEffect(() => () => current.current?.finish(false), [])

  const modal = pending && (
    <StepUpModal
      title={pending.title}
      hint={pending.hint}
      action={pending.action}
      onConfirm={(password, otp) => pending.run(otp ? { password, otp } : { password })}
      onClose={() => pending.finish(true)}
      onUnauthorized={() => {
        pending.finish(false)
        onUnauthorized()
      }}
    />
  )
  return { ask, modal }
}
