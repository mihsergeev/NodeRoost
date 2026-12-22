import { useState } from 'react'
import { ApiError, acceptNodes, type Node } from './api'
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
