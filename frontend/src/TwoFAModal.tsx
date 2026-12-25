import { useEffect, useEffectEvent, useId, useState } from 'react'
import QRCode from 'qrcode'
import {
  ApiError,
  disable2FA,
  enable2FA,
  forgetAllDevices,
  forgetDevice,
  get2FA,
  getTrustedDevices,
  setTrustDays,
  setup2FA,
  type TrustedDevices,
  type TwoFASetup,
} from './api'
import { useI18n } from './i18n'
import { useModalDismiss } from './useModalDismiss'

type Props = {
  onClose: () => void
  onUnauthorized: () => void
}

export function TwoFAModal({ onClose, onUnauthorized }: Props) {
  const { t, lang } = useI18n()
  const titleId = useId()
  const [enabled, setEnabled] = useState<boolean | null>(null)
  const [setup, setSetup] = useState<TwoFASetup | null>(null)
  const [qr, setQr] = useState<string | null>(null)
  const [otp, setOtp] = useState('')
  // Включение и выключение второго фактора подтверждается паролем: токена мало.
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Запомненные устройства: вводить код по десять раз в день на своей машине -
  // верный способ выключить 2FA совсем, поэтому срок настраивается здесь же.
  const [trusted, setTrusted] = useState<TrustedDevices | null>(null)
  const [trustedErr, setTrustedErr] = useState(false)
  const [daysInput, setDaysInput] = useState('')
  const [devBusy, setDevBusy] = useState(false)
  const dismiss = useModalDismiss(onClose, busy || devBusy)

  // Истекшая сессия - выход на вход, а не ошибка в окне. Неверный пароль или
  // код бэкенд отдает 400, так что 401 здесь значит только сессию. Отказы
  // сервера приходят по-русски, известные переводим: «Неверный текущий пароль»,
  // «Неверный код», «Код уже использован — дождитесь следующего»,
  // «Слишком много неверных попыток — подождите немного.», «2FA уже включена»,
  // «2FA уже включена — сначала отключите её», «2FA не включена».
  function fail(err: unknown, fallback = t('Ошибка')) {
    if (err instanceof ApiError && err.status === 401) onUnauthorized()
    else setError(err instanceof Error ? t(err.message) : fallback)
  }

  const handleLoadError = useEffectEvent((err: unknown) => fail(err))
  const handleTrustedError = useEffectEvent((err: unknown) => {
    if (err instanceof ApiError && err.status === 401) onUnauthorized()
    else {
      setTrusted(null)
      setTrustedErr(true)
    }
  })

  useEffect(() => {
    const controller = new AbortController()
    get2FA(controller.signal)
      .then((s) => {
        if (!controller.signal.aborted) setEnabled(s.enabled)
      })
      .catch((err) => {
        if (!controller.signal.aborted) handleLoadError(err)
      })
    return () => controller.abort()
  }, [])

  useEffect(() => {
    if (!enabled) return
    getTrustedDevices()
      .then((d) => {
        setTrusted(d)
        setDaysInput(String(d.trust_days))
      })
      .catch((err) => handleTrustedError(err))
  }, [enabled])

  // Пустое поле - не значение: Number('') дает 0, и «Сохранить» молча
  // выключал запоминание и забывал все устройства. Пустое не сохраняем, число
  // вне 0..365 или дробное - показываем ошибку, 0 - только после подтверждения.
  const daysText = daysInput.trim()
  const daysValue = Number(daysText)
  const daysValid =
    daysText !== '' && Number.isInteger(daysValue) && daysValue >= 0 && daysValue <= 365
  const daysError = daysText !== '' && !daysValid ? t('Число дней - целое от 0 до 365') : null

  async function applyDays() {
    if (!daysValid) return
    const days = daysValue
    if (
      days === 0 &&
      trusted &&
      trusted.devices.length > 0 &&
      !window.confirm(
        t('С нулем код 2FA будут спрашивать всегда, а запомненные устройства, включая это, забудутся. Продолжить?'),
      )
    ) {
      return
    }
    setDevBusy(true)
    setError(null)
    try {
      const d = await setTrustDays(days)
      setTrusted(d)
      setDaysInput(String(d.trust_days))
    } catch (err) {
      fail(err)
    } finally {
      setDevBusy(false)
    }
  }

  async function dropDevice(id: number) {
    setDevBusy(true)
    setError(null)
    try {
      await forgetDevice(id).catch((err) => {
        // уже забыто в другой вкладке: просто обновляем список
        if (!(err instanceof ApiError && err.status === 404)) throw err
      })
      setTrusted(await getTrustedDevices())
    } catch (err) {
      fail(err)
    } finally {
      setDevBusy(false)
    }
  }

  async function dropAll() {
    if (!window.confirm(t('Код 2FA будут спрашивать на всех устройствах, включая это. Продолжить?'))) {
      return
    }
    setDevBusy(true)
    setError(null)
    try {
      await forgetAllDevices()
      setTrusted(await getTrustedDevices())
    } catch (err) {
      fail(err)
    } finally {
      setDevBusy(false)
    }
  }

  useEffect(() => {
    if (!setup) {
      setQr(null)
      return
    }
    let alive = true
    QRCode.toDataURL(setup.otpauth_uri, { margin: 1, width: 240 })
      .then((url) => alive && setQr(url))
      .catch(() => alive && setQr(null))
    return () => {
      alive = false
    }
  }, [setup])

  async function startSetup() {
    setBusy(true)
    setError(null)
    try {
      setSetup(await setup2FA(password))
      setOtp('')
    } catch (err) {
      fail(err)
    } finally {
      setBusy(false)
    }
  }

  async function confirmEnable() {
    setBusy(true)
    setError(null)
    try {
      const s = await enable2FA(otp.trim(), password)
      setEnabled(s.enabled)
      setSetup(null)
      setOtp('')
      setPassword('')
    } catch (err) {
      fail(err, t('Неверный код'))
    } finally {
      setBusy(false)
    }
  }

  async function turnOff() {
    setBusy(true)
    setError(null)
    try {
      const s = await disable2FA(otp.trim(), password)
      setEnabled(s.enabled)
      setOtp('')
      setPassword('')
    } catch (err) {
      fail(err, t('Неверный код'))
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
          <h3 id={titleId}>{t('Двухфакторная аутентификация')}</h3>
          <button className="ghost" onClick={onClose} disabled={busy || devBusy}>
            {t('Закрыть')}
          </button>
        </div>

        {enabled === null ? (
          error ? <p className="form-error" role="alert">{error}</p> : <p className="muted">{t('загрузка…')}</p>
        ) : enabled ? (
          <>
            <p className="form-ok">
              {t('2FA включена. Вход требует код из приложения.')}
            </p>
            <div className="trusted-box">
              <div className="clients-head">
                <h4>{t('Запомненные устройства')}</h4>
                {trusted && trusted.devices.length > 0 && (
                  <button className="ghost small" onClick={dropAll} disabled={devBusy}>
                    {t('Забыть все')}
                  </button>
                )}
              </div>
              <p className="muted small">
                {t('На запомненном устройстве код не спрашивают, пароль - всегда. С чужой машины вход по-прежнему требует код.')}
              </p>
              <label className="field">
                <span>{t('Помнить устройство, дней (0 - спрашивать всегда)')}</span>
                <div className="trusted-days">
                  <input
                    type="number"
                    min={0}
                    max={365}
                    value={daysInput}
                    aria-invalid={daysError ? true : undefined}
                    onChange={(e) => setDaysInput(e.target.value)}
                  />
                  <button
                    onClick={applyDays}
                    disabled={
                      devBusy || !daysValid || daysText === String(trusted?.trust_days ?? '')
                    }
                  >
                    {t('Сохранить')}
                  </button>
                </div>
                {daysError && <span className="form-error small">{daysError}</span>}
              </label>
              {trusted && trusted.devices.length > 0 ? (
                <ul className="trusted-list">
                  {trusted.devices.map((d) => (
                    <li key={d.id}>
                      <div>
                        <span className="trusted-label">{d.label}</span>
                        {d.id === trusted.current_id && (
                          <>
                            {' '}
                            <span className="tag">{t('это устройство')}</span>
                          </>
                        )}
                        <span className="muted small">
                          {' '}
                          {d.ip} - {t('до {date}', {
                            date: new Date(d.expires_at).toLocaleDateString(lang),
                          })}
                        </span>
                      </div>
                      <button
                        className="ghost small"
                        onClick={() => dropDevice(d.id)}
                        disabled={devBusy}
                      >
                        {t('Забыть')}
                      </button>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className={trustedErr ? 'form-error' : 'muted small'}>
                  {trustedErr
                    ? t('Не удалось загрузить список устройств.')
                    : trusted
                      ? t('Пока ни одного - отметьте галку при следующем входе.')
                      : t('загрузка…')}
                </p>
              )}
            </div>

            <p className="muted small">
              {t('Чтобы отключить, введите текущий пароль и код из приложения-аутентификатора.')}
            </p>
            <label className="field">
              <span>{t('Текущий пароль')}</span>
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="current-password"
              />
            </label>
            <label className="field">
              <span>{t('Код из приложения (2FA)')}</span>
              <input
                value={otp}
                onChange={(e) => setOtp(e.target.value)}
                inputMode="numeric"
                placeholder="123456"
              />
            </label>
            {error && <p className="form-error">{error}</p>}
            <div className="modal-actions">
              <button
                className="danger-solid"
                onClick={turnOff}
                disabled={busy || !otp.trim() || !password}
              >
                {busy ? '…' : t('Отключить 2FA')}
              </button>
            </div>
          </>
        ) : setup ? (
          <>
            <p className="muted small">
              {t(
                'Отсканируйте QR в приложении-аутентификаторе (Google Authenticator, Aegis, 1Password) или введите ключ вручную, затем подтвердите кодом.',
              )}
            </p>
            <div className="qr-wrap">
              {qr ? (
                <img src={qr} alt="2FA QR" width={200} height={200} />
              ) : (
                <span className="muted small">{t('генерация QR…')}</span>
              )}
            </div>
            <p className="muted small">
              {t('Ключ:')} <span className="mono">{setup.secret}</span>
            </p>
            <label className="field">
              <span>{t('Код из приложения (2FA)')}</span>
              <input
                value={otp}
                onChange={(e) => setOtp(e.target.value)}
                inputMode="numeric"
                placeholder="123456"
                autoFocus
              />
            </label>
            {error && <p className="form-error">{error}</p>}
            <div className="modal-actions">
              <button className="ghost" onClick={() => setSetup(null)} disabled={busy}>
                {t('Отмена')}
              </button>
              <button onClick={confirmEnable} disabled={busy || !otp.trim()}>
                {busy ? '…' : t('Включить')}
              </button>
            </div>
          </>
        ) : (
          <>
            <p className="muted small">
              {t(
                'Добавьте второй фактор к входу в панель — одноразовый код из приложения-аутентификатора (TOTP).',
              )}
            </p>
            <label className="field">
              <span>{t('Текущий пароль')}</span>
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="current-password"
              />
            </label>
            {error && <p className="form-error">{error}</p>}
            <div className="modal-actions">
              <button onClick={startSetup} disabled={busy || !password}>
                {busy ? '…' : t('Включить 2FA')}
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  )
}
