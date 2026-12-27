import { useEffect, useId, useRef, useState } from 'react'
import {
  ApiError,
  enrollStatus,
  getToken,
  isNoAnswer,
  keyExpired,
  OS_TABS,
  osTab,
  reconnectNode,
  type EnrollResult,
  type Node,
  type NodeOs,
} from './api'
import { RevokeInvite } from './Invites'
import { useI18n } from './i18n'
import { useModalDismiss } from './useModalDismiss'
import { StepUpCancelled, useStepUp } from './StepUpModal'

type Props = {
  node: Pick<Node, 'id' | 'name' | 'os'>
  // запись ноды уже удалена прошлой попыткой: нужен только новый скрипт
  started?: boolean
  onClose: () => void
  // нода вернулась: у нее новый id
  onDone: (id: string) => void
  onUnauthorized: () => void
}

export function ReconnectModal({ node, started: startedBefore = false, onClose, onDone, onUnauthorized }: Props) {
  const { t } = useI18n()
  const titleId = useId()
  const stepUp = useStepUp(onUnauthorized)
  const [os, setOs] = useState<NodeOs>(() => osTab(node.os))
  const [busy, setBusy] = useState(false)
  // Пока ключ готовится, окно не закрываем: запись ноды уже удаляется, а
  // одноразовый скрипт показать было бы негде.
  const close = () => {
    if (!busy) onClose()
  }
  const dismiss = useModalDismiss(close)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<EnrollResult | null>(null)
  const [started, setStarted] = useState(startedBefore)
  const [newIp, setNewIp] = useState<string | null>(null)
  // одноразовый ключ просрочен, а нода так и не вернулась
  const [expired, setExpired] = useState(false)
  const [copied, setCopied] = useState<'cmd' | 'script' | null>(null)
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)

  useEffect(() => {
    if (!result || newIp || expired) return
    let alive = true
    let pending = false
    const token = getToken()
    const tick = async () => {
      if (!alive || pending || getToken() !== token) return
      pending = true
      try {
        const s = await enrollStatus(result.key_id, AbortSignal.timeout(10000))
        if (alive && getToken() === token && s.connected && s.node) {
          // Сервер переносит настройки по ключу подключения. Запись из
          // старой карточки здесь могла бы перезаписать более свежую правку.
          alive = false
          setNewIp(s.node.ip_addresses.find((ip) => !ip.includes(':')) ?? '—')
          onDone(s.node.id)
        } else if (alive && keyExpired(result)) setExpired(true)
      } catch (err) {
        if (alive && getToken() === token && err instanceof ApiError && err.status === 401) {
          alive = false
          onUnauthorized()
        }
      } finally {
        pending = false
      }
    }
    pollRef.current = setInterval(tick, 4000)
    tick()
    return () => {
      alive = false
      if (pollRef.current) clearInterval(pollRef.current)
    }
  }, [result, newIp, expired, onDone, onUnauthorized])

  async function start() {
    if (
      !started &&
      !window.confirm(
        t(
          'Переподключить «{name}»? Связь с нодой через сеть оборвется сразу, еще до запуска скрипта, а новый IP она получит после него. Зайти на нее нужно по внешнему адресу или через консоль.',
          { name: node.name },
        ),
      )
    )
      return
    setBusy(true)
    setError(null)
    try {
      // Новый ключ подключения выдается только после пароля (и кода 2FA).
      // Отмена окна - запись ноды не тронута.
      setResult(
        await stepUp.run(
          {
            title: t('Переподключение ноды'),
            hint: t('Скрипт содержит ключ, которым любая машина подключится к сети с ролями этой ноды. Подтвердите паролем.'),
            action: t('Получить скрипт'),
          },
          () => reconnectNode(node.id, os),
        ),
      )
      setStarted(true)
    } catch (err) {
      if (err instanceof StepUpCancelled) return
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized()
        return
      }
      // Ноды в списке может уже не быть, но повтор вернет скрипт для нее же.
      setError(
        isNoAnswer(err)
          ? t('Панель не прислала скрипт, а прежняя запись ноды могла быть уже удалена. Нажмите «Переподключить» еще раз.')
          : err instanceof Error ? err.message : t('Ошибка'),
      )
    } finally {
      setBusy(false)
    }
  }

  async function copy(what: 'cmd' | 'script') {
    if (!result) return
    try {
      await navigator.clipboard.writeText(what === 'cmd' ? result.join_cmd : result.script)
      setCopied(what)
      setTimeout(() => setCopied(null), 1500)
    } catch {
      /* clipboard недоступен */
    }
  }

  return (
    <>
    <div className="modal-backdrop" onClick={dismiss}>
      <div
        className="card modal modal-wide"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="clients-head">
          <h3 id={titleId}>{t('Переподключить «{name}»', { name: node.name })}</h3>
          <button className="ghost" onClick={close} disabled={busy}>
            {t('Закрыть')}
          </button>
        </div>

        {!result ? (
          <>
            <p className="muted small">
              {started
                ? t('Прежняя запись ноды уже удалена, ее настройки и права ждут машину. Прошлый скрипт перестанет работать.')
                : t('Нода будет удалена из headscale и получит новый IP из текущего диапазона при повторном подключении. Имя и владелец сохранятся. Связь с ней через сеть оборвется сразу, поэтому зайдите на нее по внешнему адресу или через консоль.')}
            </p>
            <div className="field">
              <span>{t('Операционная система')}</span>
              <div className="os-tabs">
                {OS_TABS.map(({ os: o, label }) => (
                  <button
                    key={o}
                    className={`os-tab${os === o ? ' os-tab-active' : ''}`}
                    aria-pressed={os === o}
                    onClick={() => setOs(o)}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>
            {error && <p className="form-error">{error}</p>}
            <div className="modal-actions">
              <button className="ghost" onClick={close} disabled={busy}>
                {t('Отмена')}
              </button>
              <button onClick={start} disabled={busy}>
                {busy ? t('Готовлю…') : started ? t('Новый скрипт') : t('Переподключить')}
              </button>
            </div>
          </>
        ) : (
          <>
            <p className="muted small">
              {os === 'windows'
                ? t('Выполните скрипт на ноде в PowerShell от администратора. Ключ одноразовый.')
                : os === 'macos'
                  ? t('Выполните скрипт на Mac в Терминале (нужен Homebrew). Ключ одноразовый.')
                  : os === 'android'
                    ? t('На Android скрипта нет — выполните шаги в приложении Tailscale. Ключ одноразовый.')
                    : t('Выполните скрипт на ноде под root. Ключ одноразовый.')}
            </p>
            <p className="muted small">
              {t('Окно можно закрыть. Пока нода не вернулась, новый скрипт можно получить над списком нод.')}
            </p>
            {result.join_cmd ? (
              <>
                {/* Одной командой, как при добавлении ноды: вставленный скрипт
                    консоль выполняет построчно и после ошибки идет дальше, а
                    прежняя запись ноды к этому моменту уже удалена. */}
                <pre className="enroll-script cmd-oneline">{result.join_cmd}</pre>
                <div className="enroll-actions">
                  <button onClick={() => copy('cmd')}>
                    {copied === 'cmd' ? t('Скопировано ✓') : t('Скопировать команду')}
                  </button>
                </div>
                <details className="enroll-full">
                  <summary className="muted small">
                    {t('Показать сам скрипт (если хотите сначала прочитать)')}
                  </summary>
                  <pre className="enroll-script">{result.script}</pre>
                  <div className="enroll-actions">
                    <button className="ghost small" onClick={() => copy('script')}>
                      {copied === 'script' ? t('Скопировано ✓') : t('Скопировать скрипт')}
                    </button>
                  </div>
                </details>
              </>
            ) : (
              <>
                <pre className="enroll-script">{result.script}</pre>
                <div className="enroll-actions">
                  <button onClick={() => copy('script')}>
                    {copied === 'script' ? t('Скопировано ✓') : t('Скопировать скрипт')}
                  </button>
                </div>
              </>
            )}
            <div className={`enroll-status${newIp ? ' enroll-status-ok' : ''}`}>
              <span className={`dot ${newIp ? 'dot-ok' : 'dot-unknown'}`} />
              <span>
                {newIp
                  ? t('Переподключена ✓ — новый IP: {ip}', { ip: newIp })
                  : expired
                    ? t('Срок ключа вышел, нода не подключилась. Получите новый скрипт.')
                    : t('Ждём переподключения ноды — статус обновится сам…')}
              </span>
              {!newIp && !expired && (
                <RevokeInvite
                  keyId={result.key_id}
                  name={result.hostname}
                  reconnect
                  onRevoked={() => setResult(null)}
                  onUnauthorized={onUnauthorized}
                />
              )}
              {expired && (
                <button
                  className="ghost small"
                  onClick={() => {
                    setResult(null)
                    setExpired(false)
                  }}
                >
                  {t('Новый скрипт')}
                </button>
              )}
            </div>
            <div className="modal-actions">
              <button onClick={onClose}>{newIp ? t('Готово') : t('Закрыть')}</button>
            </div>
          </>
        )}
      </div>
    </div>
    {stepUp.modal}
    </>
  )
}
