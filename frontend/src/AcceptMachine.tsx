import { useState } from 'react'
import { ApiError, acceptNodes, forgetGoneNodes, type GoneNode, type Node } from './api'
import { useI18n } from './i18n'

type Tr = (s: string, p?: Record<string, string | number>) => string

// Окно с последствиями перед «Принять машину». Пароль не нужен: принятие только
// снимает настройки прежней машины, новой оно ничего не выдает.
export function confirmAccept(t: Tr, nodes: Pick<Node, 'id' | 'name'>[]): boolean {
  const names = nodes.map((n) => `«${n.name || n.id}» (ID ${n.id})`).join(', ')
  return window.confirm(
    t(
      'Принять машины: {names}?\n\nЭти id раньше принадлежали другим машинам. Все, что панель хранила для прежних машин, будет снято: правила доступа, описание, тип и флаг «админ», шлюз выхода и выход через него, направления, агент, имена внутри сети. Маршруты, которые панель одобряла прежним машинам, будут отозваны.\n\nОтменить это нельзя. Новые машины начнут без доступов - выдайте их заново.',
      { names },
    ),
  )
}

// Принять машины на занятых id: окно с последствиями, запрос, обновление.
// Возвращает true, если приняли.
export function useAcceptMachines(onUnauthorized: () => void) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function accept(nodes: Pick<Node, 'id' | 'name'>[]): Promise<boolean> {
    if (!nodes.length || busy || !confirmAccept(t, nodes)) return false
    setBusy(true)
    setError(null)
    try {
      await acceptNodes(nodes.map((n) => n.id))
      return true
    } catch (err) {
      // 409 - машины уже приняты (в другой вкладке): итог тот же
      if (err instanceof ApiError && err.status === 409) return true
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setError(err instanceof Error ? err.message : t('Ошибка'))
      return false
    } finally {
      setBusy(false)
    }
  }

  return { accept, busy, error }
}

type BannerProps = {
  nodes: Node[]
  onAccepted: () => void
  onUnauthorized: () => void
}

// Плашка «id занят другой машиной» с кнопкой принятия: в карточке ноды - для
// нее одной, на странице нод - «Принять все (N)».
export function ReusedBanner({ nodes, onAccepted, onUnauthorized }: BannerProps) {
  const { t } = useI18n()
  const { accept, busy, error } = useAcceptMachines(onUnauthorized)
  if (!nodes.length) return null
  const single = nodes.length === 1
  return (
    <div className="card reused-banner" role="status">
      <p>
        {single
          ? t('Эта нода получила id {id}, который раньше принадлежал другой машине. Пока машину не приняли, настройки прежней на нее не действуют, а изменить ее нельзя.', { id: nodes[0].id })
          : t('Ноды получили id, которые раньше принадлежали другим машинам: {count}. Такое бывает, когда базу headscale подняли заново. Пока машины не приняты, настройки прежних на них не действуют, а изменить их нельзя.', { count: nodes.length })}
      </p>
      <button
        type="button"
        className="primary"
        disabled={busy}
        onClick={async () => {
          if (await accept(nodes)) onAccepted()
        }}
      >
        {busy ? t('Принимаем…') : single ? t('Принять машину') : t('Принять все ({count})', { count: nodes.length })}
      </button>
      {error && <p className="form-error" role="alert">{error}</p>}
    </div>
  )
}

type GoneProps = {
  nodes: GoneNode[]
  onForgotten: () => void
  onUnauthorized: () => void
}

// Ноды пропали разом: настройки держатся, пока администратор не решит, сбой это
// или удаление. Снять можно по одной или все сразу.
export function GoneBanner({ nodes, onForgotten, onUnauthorized }: GoneProps) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  if (!nodes.length) return null
  const label = (n: GoneNode) => (n.name ? `«${n.name}» (ID ${n.id})` : `ID ${n.id}`)

  async function forget(list: GoneNode[]) {
    if (
      busy ||
      !window.confirm(
        t(
          'Снять настройки пропавших нод: {names}?\n\nБудут удалены правила доступа, описание, тип и флаг «админ», шлюз выхода и выход через него, направления, агент, имена внутри сети. Если нода вернется, она начнет без них.\n\nОтменить это нельзя.',
          { names: list.map(label).join(', ') },
        ),
      )
    )
      return
    setBusy(true)
    setError(null)
    try {
      await forgetGoneNodes(list.map((n) => n.id))
      onForgotten()
    } catch (err) {
      // 409 - ноды вернулись или их уже сняли в другой вкладке: обновляем список
      if (err instanceof ApiError && err.status === 409) onForgotten()
      else if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setError(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="card reused-banner" role="status">
      <p>
        {t('Пропавшие ноды, настройки которых панель хранит: {count}. Если это сбой headscale, верните его базу, и настройки снова заработают. Если ноды удалены, снимите настройки.', { count: nodes.length })}
      </p>
      <div className="gone-list">
        {nodes.map((n) => (
          <button key={n.id} type="button" className="ghost small" disabled={busy} onClick={() => forget([n])}>
            {t('Снять')} {label(n)}
          </button>
        ))}
      </div>
      {nodes.length > 1 && (
        <button type="button" className="primary" disabled={busy} onClick={() => forget(nodes)}>
          {t('Снять все ({count})', { count: nodes.length })}
        </button>
      )}
      {error && <p className="form-error" role="alert">{error}</p>}
    </div>
  )
}
