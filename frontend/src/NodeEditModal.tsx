import { useEffect, useId, useMemo, useRef, useState } from 'react'
import {
  ApiError,
  getAgentSetup,
  renameNode,
  setExitClients,
  setNodeMeta,
  setNodeTags,
  type Node,
} from './api'
import { roleList } from './aclui'
import { useI18n } from './i18n'
import { useModalDismiss } from './useModalDismiss'
import { NODE_NAME_RE, suggestNodeName } from './nodename'
import { StepUpCancelled, agentSetupTexts, useStepUp } from './StepUpModal'
import { setUnsaved } from './unsaved'

type Props = {
  node: Node
  nodes: Node[]
  onClose: () => void
  onSaved: () => void
  onUnauthorized: () => void
}

type MetaPatch = Partial<Pick<Node,
  'description' | 'kind' | 'admin' | 'muted' | 'hidden' | 'exit_gateway' |
  'exit_via' | 'force_exit' | 'group' | 'subgroup'
>> & { exit_via_base?: string[] }

const bare = (t: string) => t.replace(/^tag:/, '')
// Те же правила, что у бэкенда (_ROLE_RE в api/nodes.py): регистр он приводит
// к нижнему, точку и подчеркивание принимает.
const ROLE_RE = /^[a-z][a-z0-9._-]*$/
const ROLE_HINT = 'Имя роли: латиница, цифры, точка, дефис и _, начинается с буквы'

export function NodeEditModal({ node, nodes, onClose, onSaved, onUnauthorized }: Props) {
  const { t } = useI18n()
  const titleId = useId()
  const stepUp = useStepUp(onUnauthorized)
  const [name, setName] = useState(node.name)
  const [kind, setKind] = useState<'server' | 'device'>(node.kind)
  const [admin, setAdmin] = useState(node.admin)
  const [muted, setMuted] = useState(node.muted)
  // Скрытая нода: не в счётчиках и без алертов, но связь и доступы живут.
  const [hidden, setHidden] = useState(node.hidden)
  const [exitGateway, setExitGateway] = useState(node.exit_gateway)
  const [exitVia, setExitVia] = useState<Set<string>>(() => new Set(node.exit_via))
  // принудительный выход: весь трафик этой ноды через выбранный шлюз (exit-node)
  const [forceExit, setForceExit] = useState(node.force_exit || '')
  const [agentCmd, setAgentCmd] = useState<string | null>(null)
  // серверная сторона той же связи: устройства, которым разрешён выход через этот
  // шлюз = те, у кого в exit_via есть id этого сервера
  const [exitClients, setExitClients_] = useState<Set<string>>(
    () => new Set(nodes.filter((n) => n.exit_via.includes(node.id)).map((n) => n.id)),
  )
  const [description, setDescription] = useState(node.description ?? '')
  const [group, setGroup] = useState(node.group ?? '')
  const [subgroup, setSubgroup] = useState(node.subgroup ?? '')
  const [roles, setRoles] = useState<Set<string>>(() => new Set(node.forced_tags.map(bare)))
  const [newRole, setNewRole] = useState('')
  // Ссылка на другую ноду закрывала окно вместе с набранным, без вопроса.
  const form = JSON.stringify([
    name, kind, admin, muted, hidden, exitGateway, [...exitVia].sort(), forceExit,
    [...exitClients].sort(), description, group, subgroup, [...roles].sort(), newRole,
  ])
  const [opened] = useState(form)
  const edited = form !== opened
  useEffect(() => {
    setUnsaved(edited)
    return () => setUnsaved(false)
  }, [edited])
  const [roleErr, setRoleErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [partial, setPartial] = useState(false)
  // часть правок уже на сервере: закрытие тоже должно обновить список
  const close = () => {
    if (edited && !window.confirm(t('Закрыть окно? Несохраненное пропадет.'))) return
    if (partial) onSaved()
    else onClose()
  }
  const dismiss = useModalDismiss(close, busy)
  // Снимок формы и результаты её собственных сохранений. Фоновый опрос может
  // менять props, пока окно открыто, но это не правки пользователя.
  const applied = useRef(node)
  const appliedClients = useRef([...exitClients].sort().join(','))

  // уже заведённые группы/подгруппы — подсказками в datalist, чтобы не плодить
  // опечатки вроде «Acme» / «acme » разными записями
  const knownGroups = useMemo(
    () => [...new Set(nodes.map((n) => n.group).filter(Boolean))].sort(),
    [nodes],
  )
  const knownSubgroups = useMemo(
    () =>
      [...new Set(
        nodes.filter((n) => !group.trim() || n.group === group.trim()).map((n) => n.subgroup).filter(Boolean),
      )].sort(),
    [nodes, group],
  )

  // серверы-шлюзы выхода — из них устройство выбирает, через что ходить в интернет
  const gateways = useMemo(
    () => nodes.filter((n) => n.exit_gateway).sort((a, b) => a.name.localeCompare(b.name)),
    [nodes],
  )

  function toggleVia(id: string) {
    setExitVia((prev) => {
      const n = new Set(prev)
      n.has(id) ? n.delete(id) : n.add(id)
      return n
    })
  }

  // устройства — из них шлюз выбирает, кому разрешить выход через себя
  const devices = useMemo(
    () => nodes.filter((n) => n.kind === 'device').sort((a, b) => a.name.localeCompare(b.name)),
    [nodes],
  )

  function toggleClient(id: string) {
    setExitClients_((prev) => {
      const n = new Set(prev)
      n.has(id) ? n.delete(id) : n.add(id)
      return n
    })
  }

  // шлюзы, через которые можно ФОРСИРОВАТЬ весь трафик этой ноды (сама себя — нельзя)
  const forceOpts = useMemo(
    () => gateways.filter((g) => g.id !== node.id),
    [gateways, node.id],
  )

  async function loadAgentCmd() {
    try {
      const agent = await stepUp.run(agentSetupTexts(t), () => getAgentSetup(node.id))
      setAgentCmd(agent.setup_oneline)
    } catch (err) {
      if (err instanceof StepUpCancelled) return
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setError(err instanceof Error ? err.message : t('Ошибка'))
    }
  }

  // известные роли сети + уже назначенные этой ноде (включая только что созданные)
  const known = useMemo(() => {
    const s = new Set(roleList(nodes))
    roles.forEach((r) => s.add(r))
    return [...s].sort()
  }, [nodes, roles])

  function toggleRole(r: string) {
    setRoles((prev) => {
      const n = new Set(prev)
      n.has(r) ? n.delete(r) : n.add(r)
      return n
    })
  }

  // Раньше кнопка молча игнорировала имя с точкой или подчеркиванием, хотя
  // бэкенд такие принимает, а про неподходящее имя ничего не говорила.
  function addRole() {
    const r = bare(newRole.trim()).toLowerCase()
    if (!r) return
    if (!ROLE_RE.test(r)) {
      setRoleErr(t(ROLE_HINT))
      return
    }
    setRoleErr(null)
    setRoles((prev) => new Set(prev).add(r))
    setNewRole('')
  }

  const suggestion = suggestNodeName(name)
  const nameOk = name.trim() === '' || NODE_NAME_RE.test(name.trim().toLowerCase())

  async function save() {
    if (busy) return
    if (!name.trim() && node.name) {
      setError(t('Введите имя ноды'))
      return
    }
    // Роль, набранная в поле и НЕ подтверждённая кнопкой «+ роль», всё равно
    // сохраняется: человек напечатал её и нажал «Сохранить» — это и есть
    // намерение. Заставлять нажимать лишнюю кнопку, а иначе молча терять ввод,
    // — верный способ потерять работу пользователя. Проверяем ее до первого
    // запроса: от негодной роли отказывал последний, а остальное уже записалось.
    const pending = bare(newRole.trim()).toLowerCase()
    if (pending && !ROLE_RE.test(pending)) {
      setRoleErr(t(ROLE_HINT))
      setError(t(ROLE_HINT))
      return
    }
    setBusy(true)
    setError(null)
    let changed = false
    try {
      const before = applied.current
      const effAdmin = kind === 'device' && admin
      const effGateway = kind === 'server' && exitGateway
      const effForce = effGateway ? '' : forceExit
      const kindChanged = kind !== before.kind
      const gatewayChanged = (kind === 'server' || kindChanged) && effGateway !== before.exit_gateway
      const forceChanged = (!effGateway || gatewayChanged) && effForce !== before.force_exit
      const patch: MetaPatch = {}
      if (kindChanged) patch.kind = kind
      if ((kind === 'device' || kindChanged) && effAdmin !== before.admin) patch.admin = effAdmin
      if (muted !== before.muted) patch.muted = muted
      if (hidden !== before.hidden) patch.hidden = hidden
      if (gatewayChanged) patch.exit_gateway = effGateway
      if (forceChanged) patch.force_exit = effForce
      const beforeVia = [...before.exit_via].sort().join(',')
      const viaChanged = kind === 'device' && [...exitVia].sort().join(',') !== beforeVia
      if (kindChanged || gatewayChanged || forceChanged || viaChanged) {
        const viaSet = new Set(kind === 'device' ? exitVia : [])
        if (effForce) viaSet.add(effForce)
        const via = [...viaSet].sort()
        if (via.join(',') !== beforeVia) {
          patch.exit_via = via
          patch.exit_via_base = before.exit_via
        }
      }
      if (description.trim() !== (before.description ?? '').trim()) patch.description = description.trim()
      if (group.trim() !== (before.group ?? '').trim()) patch.group = group.trim()
      if (subgroup.trim() !== (before.subgroup ?? '').trim()) patch.subgroup = subgroup.trim()
      const effRoles = pending ? new Set(roles).add(pending) : roles
      const newTags = [...effRoles].map((r) => `tag:${r}`)
      const oldClients = appliedClients.current.split(',')
      // Окно сохраняется несколькими запросами. Если хоть один расширяет доступ,
      // пароль спрашиваем до первого: отмена оставляет ноду нетронутой целиком.
      // Последнее слово за сервером - непредвиденный отказ спросит пароль в run.
      const newName = name.trim().toLowerCase()
      const widens =
        patch.admin ||
        patch.kind === 'server' ||
        patch.exit_gateway ||
        patch.force_exit ||
        patch.exit_via?.some((id) => !before.exit_via.includes(id)) ||
        (effGateway && [...exitClients].some((id) => !oldClients.includes(id))) ||
        newTags.some((tag) => !before.forced_tags.includes(tag.toLowerCase()))
      // имя в MagicDNS и отключение алертов доступа не дают, но тоже с паролем
      const renames = !!newName && newName !== before.name.toLowerCase()
      const quiet = !widens && (renames || patch.muted || patch.hidden)
      const texts = patch.admin
        ? {
            title: t('Админ-устройство'),
            hint: t('Флаг открывает устройству все серверы сети на всех портах. Подтвердите паролем.'),
            action: t('Сохранить'),
          }
        : quiet
          ? {
              title: t('Изменение ноды'),
              hint: t('Имя ноды в сети и отключение ее алертов меняются только с паролем.'),
              action: t('Сохранить'),
            }
          : {
              title: t('Расширение доступа'),
              hint: t('Изменение открывает ноде или через нее новый доступ в сети. Подтвердите паролем.'),
              action: t('Сохранить'),
            }
      if (widens || quiet) await stepUp.ensure(texts)
      if (Object.keys(patch).length > 0) {
        await stepUp.run(texts, () => setNodeMeta(node.id, patch))
        applied.current = { ...before, ...patch }
        changed = true
      }
      if (newName && newName !== applied.current.name.toLowerCase()) {
        const renamed = await stepUp.run(texts, () => renameNode(node.id, newName))
        applied.current = { ...applied.current, name: renamed.name }
        changed = true
      }
      // Серверная сторона выбора выхода: обновляем, каким устройствам разрешён
      // выход через этот шлюз (правит их exit_via). Идёт ПОСЛЕ set_node_meta —
      // сервер уже помечен шлюзом и его тег объявлен. Снятие галки отдельно не
      // чистим: генератор и так отбрасывает выход через non-gateway.
      if (effGateway) {
        const nowClients = [...exitClients].sort()
        if (nowClients.join(',') !== appliedClients.current) {
          await stepUp.run(texts, () => setExitClients(node.id, nowClients, oldClients.filter(Boolean)))
          appliedClients.current = nowClients.join(',')
          changed = true
        }
      }
      const oldTags = [...applied.current.forced_tags].sort().join(',')
      if (newTags.slice().sort().join(',') !== oldTags) {
        await stepUp.run(texts, () => setNodeTags(node.id, newTags, applied.current.forced_tags))
      }
      onSaved()
    } catch (err) {
      if (changed) setPartial(true)
      if (err instanceof StepUpCancelled) return
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized()
        return
      }
      setError(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      setBusy(false)
    }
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
          <h3 id={titleId}>{t('Изменить ноду')}</h3>
          <button className="ghost" onClick={close} disabled={busy}>
            {t('Закрыть')}
          </button>
        </div>

        {/* Набранное, пока запрос идет, никуда не сохранялось: окно закрывалось */}
        <fieldset className="modal-fields" disabled={busy}>
        <label className="field">
          <span>{t('Имя')}</span>
          <input value={name} onChange={(e) => setName(e.target.value)} autoFocus />
          {/* Те же правила и та же подсказка, что в мастере добавления: иначе
              негодное имя ловилось только отказом сервера после «Сохранить». */}
          {!nameOk && (
            <span className="muted small">
              {t('Это имя машины в сети: латинские буквы, цифры и дефис, без пробелов и точек. Человеческое название впишите потом в описание ноды.')}
              {suggestion && (
                <>
                  {' '}
                  <button
                    type="button"
                    className="ghost small"
                    onClick={() => setName(suggestion)}
                  >
                    {t('Назвать «{name}»', { name: suggestion })}
                  </button>
                </>
              )}
            </span>
          )}
        </label>

        <label className="field">
          <span>{t('Тип')}</span>
          <select
            className="select"
            value={kind}
            onChange={(e) => setKind(e.target.value as 'server' | 'device')}
          >
            <option value="server">{t('Сервер')}</option>
            <option value="device">{t('Устройство')}</option>
          </select>
        </label>
        {kind === 'server' && node.os?.startsWith('Windows') && (
          <p className="muted small">
            {t('Windows пропадает из сети, когда в систему никто не вошёл. Чтобы сервер был на связи всегда, выполните на нём в PowerShell от администратора:')}{' '}
            <code>tailscale set --unattended</code>
          </p>
        )}

        <label className="field field-check">
          <input
            type="checkbox"
            className="field-checkbox"
            checked={muted}
            onChange={(e) => setMuted(e.target.checked)}
          />
          <span>{t('Не слать алерты по этой ноде')}</span>
        </label>

        <label className="field field-check">
          <input
            type="checkbox"
            className="field-checkbox"
            checked={hidden}
            onChange={(e) => setHidden(e.target.checked)}
          />
          <span>{t('Скрыть: пока не нужна')}</span>
        </label>
        {hidden && (
          <p className="muted small">
            {t('Нода уедет в раздел «Скрытые» под списком: её не будет в счётчиках и по ней не придут алерты. Связь и доступы при этом работают как работали.')}
          </p>
        )}

        {muted && (
          <p className="muted small">
            {t('Наблюдение продолжается: статус и история в панели остаются, молчат только уведомления. Нода будет помечена в списке — заглушённый сервер, о котором забыли, опаснее шумного.')}
          </p>
        )}

        {kind === 'device' && (
          <label className="field field-check">
            <input
              type="checkbox"
              className="field-checkbox"
              checked={admin}
              onChange={(e) => setAdmin(e.target.checked)}
            />
            <span>{t('Админ — полный доступ ко всем серверам')}</span>
          </label>
        )}

        {kind === 'server' && (
          <>
            <label className="field field-check">
              <input
                type="checkbox"
                className="field-checkbox"
                checked={exitGateway}
                onChange={(e) => setExitGateway(e.target.checked)}
              />
              <span>{t('Шлюз выхода в интернет')}</span>
            </label>
            {exitGateway && (
              <>
                <p className="muted small">
                  {t('Сервер становится exit-нодой. Отметьте устройства, которым разрешён выход в интернет через него — это та же связь, что и в карточке устройства, просто с этой стороны. Сам себе выход шлюз не открывает.')}
                </p>
                <p className="muted small">
                  {t('Анонс exit и постоянный ip_forward включит агент ноды, в течение минуты. Без агента нода шлюзом не станет:')}{' '}
                  {agentCmd ? null : (
                    <button type="button" className="ghost small" onClick={loadAgentCmd}>
                      {t('показать команду установки')}
                    </button>
                  )}
                </p>
                {agentCmd && <pre className="enroll-script cmd-oneline">{agentCmd}</pre>}
                <div className="field">
                  <span>{t('Разрешить выход через этот шлюз устройствам')}</span>
                  {devices.length === 0 ? (
                    <span className="muted small">{t('Устройств пока нет.')}</span>
                  ) : (
                    <div className="role-chips">
                      {devices.map((d) => (
                        <button
                          key={d.id}
                          type="button"
                          className={`role-chip${exitClients.has(d.id) ? ' role-chip-on' : ''}`}
                          aria-pressed={exitClients.has(d.id)}
                          onClick={() => toggleClient(d.id)}
                        >
                          {d.name}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              </>
            )}
          </>
        )}

        {kind === 'device' && (
          <div className="field">
            <span>{t('Выход в интернет через')}</span>
            {gateways.length === 0 ? (
              <span className="muted small">
                {t('Нет шлюзов выхода. Отметьте «Шлюз выхода в интернет» на нужном сервере.')}
              </span>
            ) : (
              <>
                <div className="role-chips">
                  {gateways.map((g) => (
                    <button
                      key={g.id}
                      type="button"
                      className={`role-chip${exitVia.has(g.id) ? ' role-chip-on' : ''}`}
                      aria-pressed={exitVia.has(g.id)}
                      disabled={g.id === forceExit}
                      onClick={() => toggleVia(g.id)}
                    >
                      {g.name}
                    </button>
                  ))}
                </div>
                <span className="muted small">
                  {exitVia.size === 0
                    ? t('Ничего не отмечено — выход через шлюз запрещён: в трее Tailscale устройству не видно ни одной exit-ноды, оно ходит в интернет только своим каналом.')
                    : t('В трее Tailscale устройству видны и доступны только отмеченные шлюзы. Какой из них включить — выбирает пользователь на клиенте.')}
                </span>
              </>
            )}
          </div>
        )}

        {forceOpts.length > 0 && !(kind === 'server' && exitGateway) && (
          <label className="field">
            <span>{t('Принудительно весь трафик через шлюз')}</span>
            <select
              className="select"
              value={forceExit}
              onChange={(e) => {
                const v = e.target.value
                setForceExit(v)
                // форс подразумевает разрешение: отметим шлюз и в «Выход через»
                if (v) setExitVia((prev) => new Set(prev).add(v))
              }}
            >
              <option value="">{t('— не форсировать')}</option>
              {forceOpts.map((g) => (
                <option key={g.id} value={g.id}>
                  {g.name}
                </option>
              ))}
            </select>
            {forceExit && (
              <>
                <span className="muted small">
                  {t('Весь ИСХОДЯЩИЙ трафик этой ноды пойдёт через шлюз (exit-node, на другие ноды не течёт). Нужен агент на этой ноде — он же сохраняет доступ к ноде по её ПУБЛИЧНОМУ IP: входящие соединения (SSH, сервисы) отвечают напрямую, мимо шлюза.')}
                </span>
                {agentCmd ? (
                  <pre className="enroll-script cmd-oneline">{agentCmd}</pre>
                ) : (
                  <button type="button" className="ghost small" onClick={loadAgentCmd}>
                    {t('Нет агента? Показать команду установки')}
                  </button>
                )}
              </>
            )}
          </label>
        )}

        <div className="field-row">
          <label className="field">
            <span>{t('Группа (например организация)')}</span>
            <input
              list="nr-groups"
              value={group}
              onChange={(e) => setGroup(e.target.value)}
              maxLength={63}
              placeholder={t('например: Acme')}
            />
            <datalist id="nr-groups">
              {knownGroups.map((g) => (
                <option key={g} value={g} />
              ))}
            </datalist>
          </label>
          <label className="field">
            <span>{t('Подгруппа (например проект)')}</span>
            <input
              list="nr-subgroups"
              value={subgroup}
              onChange={(e) => setSubgroup(e.target.value)}
              maxLength={63}
              placeholder={t('например: billing')}
            />
            <datalist id="nr-subgroups">
              {knownSubgroups.map((g) => (
                <option key={g} value={g} />
              ))}
            </datalist>
          </label>
        </div>

        <label className="field">
          <span>{t('Описание')}</span>
          <textarea
            className="node-desc-input"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            rows={2}
            maxLength={500}
            placeholder={t('например: сервер мониторинга')}
          />
        </label>

        <div className="field">
          <span>{t('Роли (теги)')}</span>
          <div className="role-chips">
            {known.length === 0 ? (
              <span className="muted small">{t('ролей ещё нет — создайте ниже')}</span>
            ) : (
              known.map((r) => (
                <button
                  key={r}
                  type="button"
                  className={`role-chip${roles.has(r) ? ' role-chip-on' : ''}`}
                  aria-pressed={roles.has(r)}
                  onClick={() => toggleRole(r)}
                >
                  #{r}
                </button>
              ))
            )}
          </div>
          <div className="role-add">
            <input
              value={newRole}
              aria-label={t('Новая роль')}
              aria-invalid={roleErr ? true : undefined}
              onChange={(e) => {
                setNewRole(e.target.value)
                setRoleErr(null)
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault()
                  addRole()
                }
              }}
              placeholder={t('новая роль, напр. web')}
            />
            <button type="button" className="ghost small" onClick={addRole}>
              {t('+ роль')}
            </button>
          </div>
          {roleErr && <span className="form-error small">{roleErr}</span>}
          <span className="muted small">
            {t('Роль = группа серверов. Доступ выдаётся на роль сразу для всех её серверов.')}
          </span>
        </div>

        </fieldset>

        {error && <p className="form-error">{error}</p>}
        {partial && (
          <p className="muted small">{t('Часть изменений уже сохранена. Проверьте значения перед повтором.')}</p>
        )}
        <div className="modal-actions">
          <button className="ghost" onClick={close} disabled={busy}>
            {t('Отмена')}
          </button>
          {/* негодное имя не отправляем: ошибка приходила бы с сервера */}
          <button onClick={save} disabled={busy || !nameOk}>
            {busy ? t('Сохранение…') : t('Сохранить')}
          </button>
        </div>
      </div>
    </div>
    {stepUp.modal}
    </>
  )
}
