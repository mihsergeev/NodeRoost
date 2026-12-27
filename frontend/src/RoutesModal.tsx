import { useCallback, useEffect, useId, useRef, useState } from 'react'
import {
  ApiError,
  getAgent,
  getAgentSetup,
  reissueAgentToken,
  setAgent,
  setNodeRoutes,
  updateAgent,
  type AgentCfg,
  type Node,
} from './api'
import { canonCidr } from './cidr'
import { useI18n } from './i18n'
import { useHostResolution } from './useHostResolution'
import { useModalDismiss } from './useModalDismiss'
import { StepUpCancelled, agentSetupTexts, useStepUp } from './StepUpModal'

type Props = {
  node: Node
  onClose: () => void
  // одобрения сохранены - родитель перечитывает данные и закрывает окно
  onSaved: () => void
  // маршруты агента или Exit-node изменились - родитель только перечитывает
  // данные: окно остается открытым, чтобы добавить или убрать следующий маршрут
  onChanged: () => void
  onUnauthorized: () => void
}

const EXIT = ['0.0.0.0/0', '::/0']

export function RoutesModal({ node, onClose, onSaved, onChanged, onUnauthorized }: Props) {
  const { t, lang } = useI18n()
  const titleId = useId()
  const { close, resolve } = useHostResolution(onClose)
  // Новый маршрут или Exit-node открывают доступ через ноду: сервер принимает
  // их только после пароля (и кода 2FA). Снятие проходит сразу.
  const stepUp = useStepUp(onUnauthorized)
  const stepUpTexts = {
    title: t('Маршруты ноды'),
    hint: t('Маршрут или Exit-node открывает доступ через эту ноду. Подтвердите паролем.'),
    action: t('Сохранить'),
  }

  const [agent, setAgentCfg] = useState<AgentCfg | null>(null)
  // Команды с токеном ноды: приходят отдельно, после пароля, и опрос их не стирает.
  const [setup, setSetup] = useState<AgentCfg | null>(null)
  const [setupBusy, setSetupBusy] = useState(false)
  const [dest, setDest] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [copied, setCopied] = useState('')
  // заказ обновления агента: панель ставит его ноде, а нода примет только
  // подписанное — кнопка не даёт панели выполнить на ней произвольный код
  const [updBusy, setUpdBusy] = useState(false)
  const [updMsg, setUpdMsg] = useState<string | null>(null)
  const [updErr, setUpdErr] = useState<string | null>(null)
  // перевыпуск токена: старый умирает сразу, поэтому только с подтверждением
  const [reBusy, setReBusy] = useState(false)
  // только сохранение: пока идет поиск адреса, окно закрыть можно
  const [saving, setSaving] = useState(false)
  const locked = saving || reBusy
  const dismiss = useModalDismiss(close, locked)

  // маршруты, которые нода анонсирует САМА (не через агента) — их по-прежнему
  // одобряем галками, чтобы ручной сценарий не сломался
  const advertised = node.available_routes.filter((r) => !EXIT.includes(r))
  const base = useRef(node.approved_routes)
  const [checked, setChecked] = useState<Set<string>>(
    () => new Set(node.approved_routes.filter((r) => advertised.includes(r))),
  )

  // Пока агент не отозвался, опрашиваем чаще: карточка должна переключиться
  // сама, как только он установлен.
  const loadSeq = useRef(0)
  // Ошибка загрузки отдельно от ошибки сохранения: при 404/502 окно висело на
  // «загрузка…» без объяснения, хотя опрос раз в 15 секунд продолжал падать.
  const [loadError, setLoadError] = useState<string | null>(null)
  const load = useCallback(() => {
    // Поколение запроса: таймер тикает каждые 15 секунд, и ответ, который
    // стартовал до сохранения, приходил после него - только что добавленный
    // маршрут пропадал из списка до следующего тика.
    const seq = ++loadSeq.current
    getAgent(node.id)
      .then((cfg) => {
        if (seq !== loadSeq.current) return
        setAgentCfg(cfg)
        setLoadError(null)
      })
      .catch((err) => {
        if (err instanceof ApiError && err.status === 401) onUnauthorized()
        else if (seq === loadSeq.current) {
          setLoadError(err instanceof Error ? err.message : t('Ошибка'))
        }
      })
  }, [node.id, onUnauthorized, t])

  useEffect(() => {
    load()
    const id = setInterval(load, 15000)
    return () => clearInterval(id)
  }, [load])

  function handle(err: unknown) {
    if (err instanceof StepUpCancelled) return
    if (err instanceof ApiError && err.status === 401) onUnauthorized()
    else setError(err instanceof Error ? err.message : t('Ошибка'))
  }

  // true - сохранено; ошибку показывает сама, чтобы addRoute не стирал ввод
  async function saveAgent(routes: string[], exitNode: boolean): Promise<boolean> {
    if (!agent) return false
    // список на момент правки, а не на момент ввода пароля
    const seen = { routes: agent.routes, exit_node: agent.exit_node }
    setBusy(true)
    setSaving(true)
    setError(null)
    try {
      const saved = await stepUp.run(stepUpTexts, () => setAgent(node.id, routes, exitNode, seen))
      loadSeq.current += 1  // ответ на сохранение свежее любого поллинга
      setAgentCfg(saved)
      // Окно не закрываем: раньше оно закрывалось после каждого маршрута
      // и переключения Exit-node, и для второго маршрута открывали его заново.
      onChanged()
      return true
    } catch (err) {
      handle(err)
      return false
    } finally {
      setBusy(false)
      setSaving(false)
    }
  }

  async function addRoute() {
    const raw = dest.trim()
    if (busy || !raw || !agent) return
    setBusy(true)
    setError(null)
    try {
      let addrs = [raw]
      if (!/^[\d.]+(\/\d+)?$/.test(raw)) {
        // ввели домен — резолвим: маршруты работают по адресам, не по именам.
        // Берем все адреса, как в окнах доступа: у сайта за балансировщиком
        // их несколько, и маршрут только на первый работал через раз.
        const r = await resolve(raw)
        if (r === undefined) return
        if (!r.ips.length) throw new Error((r.note && t(r.note)) || t('не удалось определить адрес'))
        addrs = r.ips
      }
      // сравниваем канонический вид: 10.0.0.1/24 и 10.0.0.0/24 - одна подсеть
      const existing = new Set(agent.routes.map(canonCidr))
      const added = [...new Set(addrs.map(canonCidr))].filter((cidr) => !existing.has(cidr))
      if (!added.length) {
        setDest('')
        return
      }
      if (await saveAgent([...agent.routes, ...added], agent.exit_node)) setDest('')
    } catch (err) {
      handle(err)
    } finally {
      setBusy(false)
    }
  }

  async function askUpdate() {
    setUpdBusy(true)
    setUpdErr(null)
    setUpdMsg(null)
    try {
      loadSeq.current += 1
      setAgentCfg(await updateAgent(node.id))
      setUpdMsg(t('Заказано — нода проверит подпись и обновится в течение минуты'))
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setUpdErr(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      setUpdBusy(false)
    }
  }

  async function copy(text: string, tag: string) {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(tag)
      setTimeout(() => setCopied(''), 1500)
    } catch {
      /* clipboard недоступен — выделят вручную */
    }
  }

  async function saveApprovals() {
    setBusy(true)
    setSaving(true)
    setError(null)
    try {
      // Галки окно помнит с открытия, а маршруты агента могли смениться прямо в
      // нем: берем их текущий список, иначе новый маршрут стирался, а убранный
      // возвращался.
      const approved = [...manual.filter((r) => checked.has(r)), ...(agent?.routes ?? [])]
      if (node.is_exit_node) approved.push(...EXIT.filter((e) => node.available_routes.includes(e)))
      await stepUp.run(stepUpTexts, () => setNodeRoutes(node.id, approved, base.current))
      onSaved()
    } catch (err) {
      handle(err)
    } finally {
      setBusy(false)
      setSaving(false)
    }
  }

  // маршруты, анонсированные вручную (не заказанные через панель)
  const manual = advertised.filter((r) => !agent?.routes.includes(r))

  async function reissue() {
    if (
      !window.confirm(
        t('Старый токен перестанет работать сразу, и агента на ноде придётся поставить заново — команда появится здесь же. Продолжить?'),
      )
    ) {
      return
    }
    setReBusy(true)
    setUpdErr(null)
    setUpdMsg(null)
    try {
      const fresh = await stepUp.run(
        {
          title: t('Новый токен агента'),
          hint: t('В команде бессрочный токен агента этой ноды. Подтвердите паролем.'),
          action: t('Перевыпустить'),
        },
        () => reissueAgentToken(node.id),
      )
      loadSeq.current += 1
      setAgentCfg(fresh)
      setSetup(fresh)
      setUpdMsg(t('Токен выдан заново. Поставьте агента на ноде командой ниже.'))
    } catch (err) {
      if (err instanceof StepUpCancelled) return
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized()
        return
      }
      setUpdErr(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      setReBusy(false)
    }
  }

  async function showSetup() {
    setSetupBusy(true)
    setError(null)
    try {
      const fresh = await stepUp.run(agentSetupTexts(t), () => getAgentSetup(node.id))
      loadSeq.current += 1
      setAgentCfg(fresh)
      setSetup(fresh)
    } catch (err) {
      handle(err)
    } finally {
      setSetupBusy(false)
    }
  }

  // Команда с токеном или кнопка, которая ее покажет.
  function command(kind: 'setup' | 'remove', button: string) {
    // Токен перевыпустили в другой вкладке - прежняя команда уже не сработает.
    const current = setup && setup.token_at === agent?.token_at ? setup : null
    const text = kind === 'setup' ? current?.setup_oneline : current?.remove_oneline
    return text ? (
      <>
        <pre className="enroll-script cmd-oneline">{text}</pre>
        <div className="enroll-actions">
          <button className="small" onClick={() => copy(text, kind)}>
            {copied === kind ? t('Скопировано ✓') : t('Скопировать команду')}
          </button>
        </div>
      </>
    ) : (
      <div className="enroll-actions">
        <button className="ghost small" onClick={showSetup} disabled={setupBusy}>
          {setupBusy ? '…' : button}
        </button>
      </div>
    )
  }

  return (
    <>
    <div className="modal-backdrop" onClick={dismiss}>
      <div
        className="card modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="clients-head">
          <h3 id={titleId}>{t('Маршруты · {name}', { name: node.name })}</h3>
          <button className="ghost" onClick={close} disabled={locked}>
            {t('Закрыть')}
          </button>
        </div>

        {!agent ? (
          loadError
            ? <p className="form-error" role="alert">{loadError}</p>
            : <p className="muted small">{t('загрузка…')}</p>
        ) : !agent.installed ? (
          <div className="exit-setup">
            <p className="muted small">
              {t('Чтобы управлять маршрутами прямо отсюда, поставьте на ноду агента — он раз в минуту забирает настройки из панели и применяет их сам. Выполните на ноде под root один раз:')}
            </p>
            {command('setup', t('Показать команду установки'))}
            <p className="muted small">
              {t('Статус обновится сам, как только агент отзовётся.')}
            </p>
          </div>
        ) : (
          <>
            <div className="agent-state agent-state-ok">
              <span className="dot dot-ok" />
              <span>{t('Агент установлен — настройки применяются автоматически')}</span>
            </div>

            {/* Токен выдавался один раз и навсегда: утёк — сменить было нечем,
                а им заказывается сертификат на внутренние имена этой ноды. */}
            <p className="muted small">
              {agent.token_at
                ? t('Токен агента выдан {date}', {
                    date: new Date(agent.token_at).toLocaleDateString(lang),
                  })
                : t('Токен агента выдан давно')}
              {' '}
              <button className="ghost small" onClick={reissue} disabled={reBusy || busy}>
                {reBusy ? t('Выпускаем…') : t('Перевыпустить')}
              </button>
            </p>

            {updErr && <p className="form-error" role="alert">{updErr}</p>}
            {updMsg && <p className="form-ok">{updMsg}</p>}

            {/* Агент от прошлого релиза молча не умеет нового: выглядит это как
                «включил в панели — ничего не произошло». Свежие обновляются сами,
                но самому этому умению тоже надо один раз доехать до ноды. */}
            {!agent.script_current && (
              <div className="exit-setup">
                <p className="muted small">
                  {t('На ноде агент от прошлого релиза — новых возможностей панели он не понимает. Обновление ставится только с подписью: нода проверит её ключом, вшитым при установке, и чужой скрипт не примет.')}
                </p>
                <div className="enroll-actions">
                  <button onClick={askUpdate} disabled={updBusy}>
                    {updBusy ? t('Отправляем…') : t('Обновить агента')}
                  </button>
                </div>
                {command('setup', t('…или командой на ноде'))}
              </div>
            )}

            <label className="route-row">
              <input
                type="checkbox"
                checked={agent.exit_node}
                disabled={busy}
                onChange={(e) => saveAgent(agent.routes, e.target.checked)}
              />
              <span className="route-cidr">{t('Exit-node')}</span>
              <span className="muted small">
                {t('ВСЁ или НИЧЕГО: клиент, выбравший эту ноду, гонит через неё весь свой трафик. «Только определённые сайты через VPN» так не делается — для этого маршрут ниже.')}
              </span>
            </label>

            <p className="muted small route-section">
              {t('Через эту ноду ходить только на эти адреса (остальной трафик клиента — напрямую):')}
            </p>
            {agent.routes.length === 0 ? (
              <p className="muted small">{t('маршрутов нет')}</p>
            ) : (
              <div className="ent-chips">
                {/* ключ с номером: в старых настройках одна строка могла
                    повторяться, а одинаковые ключи React путает */}
                {agent.routes.map((r, i) => (
                  <span key={`${i}:${r}`} className="ent-chip mono">
                    {r}
                    {node.subnet_routes.includes(r) && <span className="tag-chip">{t('активен')}</span>}
                    <button
                      className="chip-x"
                      disabled={busy}
                      aria-label={t('Убрать')}
                      onClick={() => {
                        if (window.confirm(t('Убрать маршрут {cidr}? Ноды перестанут ходить на эти адреса через «{name}».', { cidr: r, name: node.name })))
                          saveAgent(agent.routes.filter((x) => x !== r), agent.exit_node)
                      }}
                    >
                      ×
                    </button>
                  </span>
                ))}
              </div>
            )}
            <div className="route-input-row">
              <input
                value={dest}
                disabled={busy}
                aria-label={t('Новый маршрут: адрес, подсеть или домен')}
                onChange={(e) => setDest(e.target.value)}
                placeholder="203.0.113.7, 10.0.0.0/24, service.example.com"
                onKeyDown={(e) => e.key === 'Enter' && addRoute()}
              />
              <button className="ghost small" onClick={addRoute} disabled={busy || !dest.trim()}>
                {busy ? t('…') : t('+ Маршрут')}
              </button>
            </div>
            <p className="muted small">
              {t('Нода применит изменения в течение минуты, одобрение произойдёт само.')}
            </p>

            <details className="cmd-raw">
              <summary className="muted small">{t('Снять агента с ноды')}</summary>
              {command('remove', t('Показать команду'))}
            </details>
          </>
        )}

        {node.advertises_exit_node && !node.is_exit_node && (
          <p className="muted small route-section">
            {node.kind === 'server'
              ? t('Нода предлагает себя как выход в интернет. Чтобы разрешить, откройте «Изменить» и отметьте «Шлюз выхода в интернет».')
              : t('Нода предлагает себя как выход в интернет, но шлюзом бывает только сервер. Чтобы разрешить, откройте «Изменить», выберите тип «Сервер» и отметьте «Шлюз выхода в интернет».')}
          </p>
        )}

        {manual.length > 0 && (
          <>
            <p className="muted small route-section">
              {t('Нода анонсирует сама (не из панели) — одобрить:')}
            </p>
            {node.kind === 'device' && (
              <p className="muted small">
                {t('Если тип ноды не выбран вручную, с одобренным маршрутом она станет сервером: на нее начнут действовать правила для «всех серверов». Тип меняется в «Изменить».')}
              </p>
            )}
            {manual.map((r) => (
              <label key={r} className="route-row">
                <input
                  type="checkbox"
                  checked={checked.has(r)}
                  onChange={() =>
                    setChecked((prev) => {
                      const next = new Set(prev)
                      next.has(r) ? next.delete(r) : next.add(r)
                      return next
                    })
                  }
                />
                <span className="route-cidr mono">{r}</span>
                {node.subnet_routes.includes(r) && <span className="tag-chip">{t('активен')}</span>}
              </label>
            ))}
            <div className="modal-actions">
              <button onClick={saveApprovals} disabled={busy}>
                {busy ? t('Сохранение…') : t('Сохранить')}
              </button>
            </div>
          </>
        )}

        {error && <p className="form-error">{error}</p>}
        <div className="modal-actions">
          <button className="ghost" onClick={close} disabled={locked}>
            {t('Закрыть')}
          </button>
        </div>
      </div>
    </div>
    {stepUp.modal}
    </>
  )
}
