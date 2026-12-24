import { useEffect, useId, useState } from 'react'
import { ApiError, changePassword, get2FA } from './api'
import { useI18n } from './i18n'
import { useModalDismiss } from './useModalDismiss'

type Props = {
  onClose: () => void
  onUnauthorized: () => void
}

export function PasswordModal({ onClose, onUnauthorized }: Props) {
  const { t } = useI18n()
  const titleId = useId()
  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const [confirm, setConfirm] = useState('')
  const [busy, setBusy] = useState(false)
  const dismiss = useModalDismiss(onClose, busy)
  const [error, setError] = useState<string | null>(null)
  const [done, setDone] = useState(false)
  // Код 2FA: при включенной 2FA сервер без него пароль не меняет. Статус узнаем
  // заранее, а если запрос не прошел - поле откроет ответ «otp_required».
  const [needOtp, setNeedOtp] = useState(false)
  const [otp, setOtp] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    get2FA(controller.signal)
      .then((s) => {
        if (!controller.signal.aborted && s.enabled) setNeedOtp(true)
      })
      .catch(() => {
        // статус не узнали - поле покажем по ответу сервера на смену пароля
      })
    return () => controller.abort()
  }, [])

  const tooShort = next.length > 0 && next.length < 8
  const mismatch = confirm.length > 0 && next !== confirm
  const canSubmit =
    !!current && next.length >= 8 && next === confirm && (!needOtp || !!otp.trim()) && !busy

  async function submit() {
    setBusy(true)
    setError(null)
    try {
      await changePassword(current, next, needOtp ? otp.trim() : undefined)
      setDone(true)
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
      setError(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="modal-backdrop" onClick={dismiss}>
      <div
        className="card modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="clients-head">
          <h3 id={titleId}>{t('Сменить пароль')}</h3>
          <button className="ghost" onClick={onClose} disabled={busy}>
            {t('Закрыть')}
          </button>
        </div>

        {done ? (
          <>
            <p className="form-ok">
              {t('Пароль изменён. Все прежние сессии завершены.')}
            </p>
            <div className="modal-actions">
              <button onClick={onClose}>{t('Готово')}</button>
            </div>
          </>
        ) : (
          <>
            <p className="muted small">
              {t('Смена пароля завершит все другие активные сессии.')}
            </p>
            <label className="field">
              <span>{t('Текущий пароль')}</span>
              <input
                type="password"
                value={current}
                onChange={(e) => setCurrent(e.target.value)}
                autoComplete="current-password"
                autoFocus
              />
            </label>
            <label className="field">
              <span>{t('Новый пароль (мин. 8 символов)')}</span>
              <input
                type="password"
                value={next}
                onChange={(e) => setNext(e.target.value)}
                autoComplete="new-password"
              />
            </label>
            <label className="field">
              <span>{t('Повторите новый пароль')}</span>
              <input
                type="password"
                value={confirm}
                onChange={(e) => setConfirm(e.target.value)}
                autoComplete="new-password"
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
            {tooShort && (
              <p className="form-error">{t('Пароль должен быть не короче 8 символов')}</p>
            )}
            {mismatch && <p className="form-error">{t('Пароли не совпадают')}</p>}
            {error && <p className="form-error">{error}</p>}
            <div className="modal-actions">
              <button className="ghost" onClick={onClose} disabled={busy}>
                {t('Отмена')}
              </button>
              <button onClick={submit} disabled={!canSubmit}>
                {busy ? '…' : t('Сменить пароль')}
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  )
}
