import { useEffect, useId, useState, type FormEvent } from 'react'
import { ApiError, get2FA } from './api'
import { useI18n } from './i18n'
import { useModalDismiss } from './useModalDismiss'

type Props = {
  title: string
  hint: string
  action: string
  // Запрос с паролем и кодом. Ошибку бросает как есть: окно разберет 401,
  // «otp_required» и неверный пароль само.
  onConfirm: (password: string, otp?: string) => Promise<void>
  onClose: () => void
  onUnauthorized: () => void
}

// Подтверждение паролем (и кодом 2FA, если она включена) перед выдачей того, что
// дает доступ без входа в панель: архива бэкапа и API-ключа headscale.
export function StepUpModal({ title, hint, action, onConfirm, onClose, onUnauthorized }: Props) {
  const { t } = useI18n()
  const titleId = useId()
  const dismiss = useModalDismiss(onClose)
  const [password, setPassword] = useState('')
  const [needOtp, setNeedOtp] = useState(false)
  const [otp, setOtp] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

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

  const canSubmit = !!password && (!needOtp || !!otp.trim()) && !busy

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!canSubmit) return
    setBusy(true)
    setError(null)
    try {
      await onConfirm(password, needOtp ? otp.trim() : undefined)
      onClose()
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized()
        return
      }
      if (err instanceof ApiError && err.status === 400 && err.message === 'otp_required') {
        setNeedOtp(true)
        setError(t('Введите код из приложения-аутентификатора'))
        return
      }
      // Код одноразовый: после отказа нужен новый.
      setOtp('')
      setError(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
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
          <button type="button" className="ghost" onClick={onClose}>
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
            />
          </label>
        )}
        {error && <p className="form-error">{error}</p>}
        <div className="modal-actions">
          <button type="button" className="ghost" onClick={onClose}>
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
