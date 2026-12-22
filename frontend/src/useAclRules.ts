import { useCallback, useEffect, useRef, useState } from 'react'
import { expiresMs } from './aclrules'
import { ApiError, getPolicyRules, getToken, putPolicyRules, reusedIds, type AclRule, type AclRules } from './api'
import { useI18n } from './i18n'
import { StepUpCancelled, useStepUp } from './StepUpModal'

function validSnapshot(snapshot: AclRules | null) {
  return Array.isArray(snapshot?.rules) && typeof snapshot.revision === 'string' && !!snapshot.revision
}

export function useAclRules(onUnauthorized: () => void) {
  const { t } = useI18n()
  const [snapshot, setSnapshot] = useState<AclRules | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const requestInFlight = useRef(false)
  // Окно подтверждения (новое правило расширяет доступ): рендерит страница,
  // которая пользуется хуком, - поле stepUpModal.
  const stepUp = useStepUp(onUnauthorized)

  const read = useCallback(async (previousError?: string) => {
    const token = getToken()
    try {
      const current = await getPolicyRules()
      if (!validSnapshot(current)) {
        throw new Error(t('Не удалось загрузить правила доступа'))
      }
      setSnapshot(current)
    } catch (err) {
      if (err instanceof ApiError && err.status === 401 && getToken() !== token) return
      setSnapshot(null)
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else {
        const loadError = err instanceof Error ? err.message : t('Не удалось загрузить правила доступа')
        setError(previousError ? previousError + ' ' + loadError : loadError)
      }
    }
  }, [onUnauthorized, t])

  const reload = useCallback(async () => {
    if (requestInFlight.current) return
    requestInFlight.current = true
    setLoading(true)
    setError(null)
    try {
      await read()
    } finally {
      requestInFlight.current = false
      setLoading(false)
    }
  }, [read])

  useEffect(() => {
    void reload()
  }, [reload])

  // Срок ближайшего доступа вышел - панель его сняла: перечитываем список, иначе
  // правка ушла бы со старой версией набора и вернулась отказом. Ошибку не
  // показываем: человек ничего не нажимал, а список на экране еще годен.
  useEffect(() => {
    if (!snapshot) return
    const next = Math.min(...snapshot.rules.map(expiresMs))
    if (!Number.isFinite(next)) return
    // 5 с сверх срока - на снятие; не чаще раза в 15 с и не дольше предела setTimeout
    const wait = Math.min(Math.max(next - Date.now() + 5_000, 15_000), 2_000_000_000)
    let stale = false
    const id = setTimeout(async () => {
      // requestInFlight не занимаем: пока идет этот запрос, человек может
      // сохранять правку, и она важнее - ответ тогда отбрасываем
      const current = await getPolicyRules().catch(() => null)
      if (stale) return
      const fresh = !requestInFlight.current && validSnapshot(current) ? current : null
      setSnapshot((s) => fresh ?? (s && { ...s })) // копия - взвести таймер заново
    }, wait)
    return () => {
      stale = true
      clearTimeout(id)
    }
  }, [snapshot])

  async function save(next: AclRule[]) {
    if (!snapshot || requestInFlight.current) return
    const token = getToken()
    requestInFlight.current = true
    setSaving(true)
    setError(null)
    try {
      const revision = snapshot.revision
      // Новое или измененное правило сервер сохраняет только после пароля (и
      // кода 2FA); удаление проходит сразу. Отмена окна - правила не тронуты.
      const updated = await stepUp.run(
        {
          title: t('Изменение доступов'),
          hint: t('Новое правило или более долгий срок открывает доступ в сети. Подтвердите паролем.'),
          action: t('Сохранить'),
        },
        () => putPolicyRules(next, revision),
      )
      if (validSnapshot(updated)) setSnapshot(updated)
      else {
        setSnapshot(null)
        setError(t('Не удалось загрузить правила доступа'))
      }
    } catch (err) {
      if (err instanceof StepUpCancelled) return
      if (err instanceof ApiError && err.status === 401) {
        if (getToken() === token) onUnauthorized()
      } else if (err instanceof ApiError && err.status === 409 && !reusedIds(err)) {
        const conflict = t('Правила доступа изменились. Проверьте актуальные правила и повторите правку.')
        setSnapshot(null)
        setError(conflict)
        await read(conflict)
      } else setError(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      requestInFlight.current = false
      setSaving(false)
    }
  }

  return { rules: snapshot?.rules ?? null, loading, saving, error, reload, save, stepUpModal: stepUp.modal }
}
