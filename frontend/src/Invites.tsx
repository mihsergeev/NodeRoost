import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ApiError,
  dropReconnecting,
  listInvites,
  listReconnecting,
  revokeInvite,
  type Invite,
  type Reconnecting,
} from './api'
import { useI18n } from './i18n'
import { ReconnectModal } from './ReconnectModal'

// Отозвать приглашение: общая часть списка и окон «Добавить» и «Переподключить».
function useRevoke(onUnauthorized: () => void) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  /** true - приглашения больше нет: отозвали сейчас, раньше или срок вышел. */
  async function revoke(keyId: string, name: string, reconnect: boolean): Promise<boolean> {
    const question = reconnect
      ? t('Отозвать ссылку переподключения «{name}»? Прежней записи ноды уже нет: пока не выдать новую ссылку, она останется вне сети.', { name })
      : t('Отозвать приглашение «{name}»? Подключиться по нему будет нельзя, даже если скрипт уже скачали.', { name })
    return run(question, () => revokeInvite(keyId))
  }

  /** Нода не вернется: снять ее настройки. */
  function forget(id: string, name: string): Promise<boolean> {
    const question = t('Убрать «{name}» насовсем? Ее правила доступа, маршруты и заметка снимутся.', { name })
    return run(question, () => dropReconnecting(id))
  }

  async function run(question: string, action: () => Promise<void>): Promise<boolean> {
    if (busy || !window.confirm(question)) return false
    setBusy(true)
    setError(null)
    try {
      await action()
      return true
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) return true
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setError(err instanceof Error ? err.message : t('Ошибка'))
      return false
    } finally {
      setBusy(false)
    }
  }
  return { busy, error, revoke, forget }
}

// Кнопка в окне, которое только что выдало скрипт.
export function RevokeInvite({ keyId, name, reconnect = false, onRevoked, onUnauthorized }: {
  keyId: string
  name: string
  reconnect?: boolean
  onRevoked: () => void
  onUnauthorized: () => void
}) {
  const { t } = useI18n()
  const { busy, error, revoke } = useRevoke(onUnauthorized)
  return (
    <>
      <button
        type="button"
        className="ghost small"
        disabled={busy}
        onClick={async () => {
          if (await revoke(keyId, name, reconnect)) onRevoked()
        }}
      >
        {busy ? t('Отзываю…') : t('Отозвать')}
      </button>
      {error && <span className="form-error" role="alert">{error}</span>}
    </>
  )
}

// Выданные приглашения, по которым еще никто не подключился. Живут не дольше
// часа, поэтому обычно плашки нет. Начатое переподключение видно и дольше: записи
// ноды уже нет, и новый скрипт для нее больше негде получить.
export function InvitesBanner({ reload, onChanged, onOpenNode, onUnauthorized }: {
  // меняется, когда список пора перечитать (закрыли окно подключения)
  reload: unknown
  onChanged: () => void
  onOpenNode: (id: string) => void
  onUnauthorized: () => void
}) {
  const { t, lang } = useI18n()
  const [invites, setInvites] = useState<Invite[]>([])
  const [waiting, setWaiting] = useState<Reconnecting[]>([])
  const [again, setAgain] = useState<Reconnecting | null>(null)
  const returned = useRef<string | null>(null)
  const { busy, error, revoke, forget } = useRevoke(onUnauthorized)
  const seq = useRef(0)

  // Дополнение к списку нод: сбой headscale там уже показан.
  const load = useCallback(async () => {
    const mine = ++seq.current
    const [next, reconnects] = await Promise.all([
      listInvites().catch(() => null),
      listReconnecting().catch(() => null),
    ])
    if (mine !== seq.current) return
    if (next) setInvites(next)
    if (reconnects) setWaiting(reconnects)
  }, [])

  useEffect(() => {
    load()
    const id = window.setInterval(load, 30000)
    return () => {
      ++seq.current
      window.clearInterval(id)
    }
  }, [load, reload])

  const lapsed = waiting.filter((w) => !invites.some((i) => i.key_id === w.key_id))
  if (!invites.length && !lapsed.length && !again && !error) return null
  const time = (iso: string) =>
    new Date(iso).toLocaleTimeString(lang, { hour: '2-digit', minute: '2-digit' })
  const renew = (w: Reconnecting | undefined) =>
    w && (
      <button type="button" className="ghost small" disabled={busy} onClick={() => setAgain(w)}>
        {t('Новый скрипт')}
      </button>
    )
  return (
    <>
    {(invites.length > 0 || lapsed.length > 0 || error) && (
    <div className="card invites">
      {invites.length + lapsed.length > 0 && (
        <p>{t('Приглашения, по которым еще не подключились: {count}', { count: invites.length + lapsed.length })}</p>
      )}
      <ul>
        {invites.map((i) => (
          <li key={i.key_id}>
            <span>
              <b>{i.name}</b>{' '}
              <span className="muted small">
                {[
                  i.reconnect && t('переподключение'),
                  i.kind && (i.kind === 'server' ? t('сервер') : t('устройство')),
                  t('выдано в {time}', { time: time(i.created_at) }) + (i.by ? ` (${i.by})` : ''),
                  t('действует до {time}', { time: time(i.expires_at) }),
                  i.opened && t('скрипт уже скачан'),
                ].filter(Boolean).join(' · ')}
              </span>
            </span>
            {renew(waiting.find((w) => w.key_id === i.key_id))}
            <button
              type="button"
              className="ghost small"
              disabled={busy}
              onClick={async () => {
                const gone = await revoke(i.key_id, i.name, i.reconnect)
                if (gone) setInvites((list) => list.filter((x) => x.key_id !== i.key_id))
                else load()
                onChanged()
              }}
            >
              {t('Отозвать')}
            </button>
          </li>
        ))}
        {lapsed.map((w) => (
          <li key={w.id}>
            <span>
              <b>{w.name}</b>{' '}
              <span className="muted small">
                {t('переподключение: ссылка больше не действует, а нода не вернулась. Ее настройки панель хранит еще сутки.')}
              </span>
            </span>
            {renew(w)}
            <button
              type="button"
              className="ghost small"
              disabled={busy}
              onClick={async () => {
                if (await forget(w.id, w.name)) setWaiting((list) => list.filter((x) => x.id !== w.id))
                onChanged()
              }}
            >
              {t('Убрать')}
            </button>
          </li>
        ))}
      </ul>
      {error && <p className="form-error" role="alert">{error}</p>}
    </div>
    )}
    {again && (
      <ReconnectModal
        node={{ id: again.id, name: again.name, os: '' }}
        started
        onClose={() => {
          setAgain(null)
          load()
          onChanged()
          if (returned.current) onOpenNode(returned.current)
          returned.current = null
        }}
        onDone={(id) => {
          returned.current = id
          onChanged()
        }}
        onUnauthorized={onUnauthorized}
      />
    )}
    </>
  )
}
