import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, listInvites, revokeInvite, type Invite } from './api'
import { useI18n } from './i18n'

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
    if (busy || !window.confirm(question)) return false
    setBusy(true)
    setError(null)
    try {
      await revokeInvite(keyId)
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
  return { busy, error, revoke }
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
// часа, поэтому обычно плашки нет.
export function InvitesBanner({ reload, onChanged, onUnauthorized }: {
  // меняется, когда список пора перечитать (закрыли окно подключения)
  reload: unknown
  onChanged: () => void
  onUnauthorized: () => void
}) {
  const { t, lang } = useI18n()
  const [invites, setInvites] = useState<Invite[]>([])
  const { busy, error, revoke } = useRevoke(onUnauthorized)
  const seq = useRef(0)

  // Дополнение к списку нод: сбой headscale там уже показан.
  const load = useCallback(async () => {
    const mine = ++seq.current
    const next = await listInvites().catch(() => null)
    if (next && mine === seq.current) setInvites(next)
  }, [])

  useEffect(() => {
    load()
    const id = window.setInterval(load, 30000)
    return () => {
      ++seq.current
      window.clearInterval(id)
    }
  }, [load, reload])

  if (!invites.length && !error) return null
  const time = (iso: string) =>
    new Date(iso).toLocaleTimeString(lang, { hour: '2-digit', minute: '2-digit' })
  return (
    <div className="card invites">
      {invites.length > 0 && (
        <p>{t('Приглашения, по которым еще не подключились: {count}', { count: invites.length })}</p>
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
      </ul>
      {error && <p className="form-error" role="alert">{error}</p>}
    </div>
  )
}
