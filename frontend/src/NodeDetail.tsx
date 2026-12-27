import { useEffect, useEffectEvent, useMemo, useRef, useState } from 'react'
import {
  ApiError,
  expireNode,
  getAgent,
  getDirections,
  getDnsRecords,
  updateAgent,
  type AclRule,
  type AgentCfg,
  type Direction,
  type DnsRecord,
  type Node,
} from './api'
import { ReusedBanner } from './AcceptMachine'
import { AccessCheckModal } from './AccessCheckModal'
import { nodeDirections, selKey, sharedRules, toggleRule } from './aclrules'
import { dnsGrantTarget, dnsTargetIsDevice, groupGrants, portLabel, selLabel } from './aclui'
import { RuleChip } from './RuleChip'
import { TermModal } from './TermModal'
import { GrantModal } from './GrantModal'
import { Menu } from './Menu'
import { NodeEditModal } from './NodeEditModal'
import { ReconnectModal } from './ReconnectModal'
import { RoutesModal } from './RoutesModal'
import { CountryFlag } from './CountryFlag'
import { OsIcon } from './OsIcon'
import { useI18n } from './i18n'
import { useAclRules } from './useAclRules'

const EXIT_CIDRS = ['0.0.0.0/0', '::/0']

// дата+время на языке интерфейса; пусто → прочерк
function fmt(iso: string | null, lang: string): string {
  if (!iso) return '—'
  const d = new Date(iso)
  return `${d.toLocaleDateString(lang)} ${d.toLocaleTimeString(lang)}`
}

type Props = {
  node: Node
  nodes: Node[]
  onBack: () => void
  onChanged: () => void
  onDelete: () => void
  onUnauthorized: () => void
  embedded?: boolean
  // держать карточку, пока открыто любое ее окно: в нем введенное, а при
  // переподключении - одноразовый скрипт
  onPin?: (node: Node | null) => void
  onOpenNode?: (id: string) => void
}

export function NodeDetail({
  node,
  nodes,
  onBack,
  onChanged,
  onDelete,
  onUnauthorized,
  embedded = false,
  onPin,
  onOpenNode,
}: Props) {
  const { t, lang } = useI18n()
  const {
    rules,
    loading: rulesLoading,
    saving,
    error: rulesError,
    reload: reloadRules,
    save: saveRules,
    store: storeRules,
    stepUpModal,
  } = useAclRules(onUnauthorized)
  const [editOpen, setEditOpen] = useState(false)
  const [routesOpen, setRoutesOpen] = useState(false)
  const [reconnectOpen, setReconnectOpen] = useState(false)
  const [addRole, setAddRole] = useState<'target' | 'source' | null>(null)
  // доступ к цели имени из предупреждения DNS: окно «кто может подключаться» к
  // той ноде, с этой нодой уже отмеченной
  const [dnsGrant, setDnsGrant] = useState<Node | null>(null)
  const [editRule, setEditRule] = useState<AclRule | null>(null)
  const [checkOpen, setCheckOpen] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [copied, setCopied] = useState<string | null>(null)
  // Состояние агента показываем прямо здесь: раньше оно жило только в окне
  // «Маршруты», и на вопрос «обновлён ли агент» приходилось искать его там.
  const [loadedAgent, setAgentCfg] = useState<AgentCfg | null>(null)
  const agent = node.reused ? null : loadedAgent
  const [agentBusy, setAgentBusy] = useState(false)
  const [agentMsg, setAgentMsg] = useState<string | null>(null)

  // Ноде сменили тип или она пропала, пока открыто окно: автообновление закрывало
  // его вместе с введенным и ошибкой и уводило в другой раздел.
  const windowOpen =
    editOpen || routesOpen || reconnectOpen || !!addRole || !!dnsGrant || !!editRule || checkOpen
  useEffect(() => {
    onPin?.(windowOpen ? node : null)
  }, [windowOpen, node, onPin])
  // id ноды, вернувшейся после «Переподключить»: карточку откроем ее, а не первую в списке
  const returned = useRef<string | null>(null)

  // ушли с карточки - удержание снимаем, иначе удаленная нода вернулась бы в список
  useEffect(() => () => onPin?.(null), [onPin])

  // Истекшая сессия - на вход, как в остальных запросах карточки; прочие
  // ошибки по-прежнему просто прячут блок агента.
  const handleAgentError = useEffectEvent((err: unknown) => {
    if (err instanceof ApiError && err.status === 401) onUnauthorized()
    else setAgentCfg(null)
  })

  useEffect(() => {
    let alive = true
    // Агент на занятом id - прежней машины: до принятия его не показываем.
    if (node.reused) return
    getAgent(node.id)
      .then((a) => alive && setAgentCfg(a))
      .catch((err) => {
        if (alive) handleAgentError(err)
      })
    return () => {
      alive = false
    }
  }, [node.id, node.reused, routesOpen])

  // Заказанное обновление нода ставит в течение минуты: ждем ее отчета, иначе
  // карточка до перезахода писала бы «от прошлого релиза». Дольше пяти минут не
  // ждем: нода может быть и не на связи.
  const [agentOrdered, setAgentOrdered] = useState(false)
  // Агента ставят при открытой карточке: без опроса она так и писала «не установлен».
  const awaitingAgent = !!agent && !agent.installed
  useEffect(() => {
    if (!awaitingAgent) return
    let alive = true
    const poll = setInterval(() => {
      getAgent(node.id).then((a) => alive && setAgentCfg(a), () => {})
    }, 20_000)
    return () => {
      alive = false
      clearInterval(poll)
    }
  }, [awaitingAgent, node.id])
  const agentUpdated = useEffectEvent((a: AgentCfg) => {
    setAgentCfg(a)
    if (!a.script_current) return
    setAgentOrdered(false)
    setAgentMsg(t('Агент обновлен.'))
    onChanged()
  })
  useEffect(() => {
    if (!agentOrdered) return
    let alive = true
    const poll = setInterval(() => {
      getAgent(node.id).then((a) => alive && agentUpdated(a), () => {})
    }, 15_000)
    const giveUp = setTimeout(() => setAgentOrdered(false), 5 * 60_000)
    return () => {
      alive = false
      clearInterval(poll)
      clearTimeout(giveUp)
    }
  }, [agentOrdered, node.id])

  // Имена внутри сети, которые нода получит, а до цели не дойдет (нет правила).
  // Пересчитываем при смене правил: панель считает доступ по той же политике.
  const [dnsLost, setDnsLost] = useState<DnsRecord[]>([])
  useEffect(() => {
    let alive = true
    getDnsRecords()
      .then((r) => {
        if (!alive) return
        setDnsLost(r.records.filter((x) => x.enabled && x.unreachable?.some((n) => n.id === node.id)))
      })
      .catch(() => alive && setDnsLost([]))
    return () => {
      alive = false
    }
  }, [node.id, rules])

  // Направления дают доступ к внешним адресам, хотя среди правил их нет.
  const [directions, setDirections] = useState<Direction[]>([])
  useEffect(() => {
    let alive = true
    getDirections()
      .then((r) => alive && setDirections(r.directions))
      .catch(() => {})
    return () => {
      alive = false
    }
  }, [node.id, rules])

  async function upgradeAgent() {
    setAgentBusy(true)
    setAgentMsg(null)
    try {
      setAgentCfg(await updateAgent(node.id))
      setAgentOrdered(true)
      setAgentMsg(t('Обновление заказано — нода поставит его в течение минуты.'))
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized()
        return
      }
      setAgentMsg(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      setAgentBusy(false)
    }
  }


  // «имя (IP)» — удобно вставлять в тикеты/конфиги; берём IPv4 ноды
  const v4 = node.ip_addresses.find((ip) => !ip.includes(':'))
  const nameWithIp = v4 ? `${node.name} (${v4})` : ''

  async function copyValue(text: string, tag: string) {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(tag)
      setTimeout(() => setCopied(null), 1500)
    } catch {
      /* clipboard недоступен (не-HTTPS/нет прав) — пользователь выделит вручную */
    }
  }

  // «Кто может подключаться сюда» (входящие, dst=нода) и «Куда ходит эта нода» (исходящие, src=нода).
  const inRows = useMemo(
    () => groupGrants(rules ?? [], 'server').find((g) => g.entity.kind === 'node' && g.entity.value === node.id)?.rows ?? [],
    [rules, node.id],
  )
  const outRows = useMemo(
    () => groupGrants(rules ?? [], 'who').find((g) => g.entity.kind === 'node' && g.entity.value === node.id)?.rows ?? [],
    [rules, node.id],
  )

  const sharedIn = useMemo(() => sharedRules(rules ?? [], node, nodes, 'target'), [rules, node, nodes])
  const sharedOut = useMemo(() => sharedRules(rules ?? [], node, nodes, 'source'), [rules, node, nodes])
  const directionsOut = useMemo(() => nodeDirections(directions, node), [directions, node])
  const admins = node.kind === 'server' ? nodes.filter((n) => n.admin && n.id !== node.id) : []

  function handle(err: unknown) {
    if (err instanceof ApiError && err.status === 401) onUnauthorized()
    else setError(err instanceof Error ? err.message : t('Ошибка'))
  }

  // редактируемые строки доступа (порт → чипы); role задаёт стрелку
  const renderRows = (rows: typeof inRows, role: 'target' | 'source') =>
    rows.map((row) => (
      <div key={row.port} className="grant-row">
        <span className="port-badge">{portLabel(row.port, t)}</span>
        <span className="grant-arrow">{role === 'target' ? '←' : '→'}</span>
        <span className="ent-chips">
          {row.others.map(({ sel, rule }) => (
            <RuleChip
              key={selKey(sel)}
              sel={sel}
              rule={rule}
              nodes={nodes}
              disabled={saving || rulesLoading}
              onEdit={() => setEditRule(rule)}
              onRemove={() => {
                if (rules) void saveRules(toggleRule(rules, rule.src, rule.dst, rule.ports, false))
              }}
            />
          ))}
        </span>
      </div>
    ))

  // Доступ по общему правилу: снять его здесь значило бы снять у всех, поэтому
  // только показываем, откуда он.
  const renderShared = (shared: AclRule[], role: 'target' | 'source') =>
    shared.length > 0 && (
      <>
        {shared.map((r) => {
          const [own, other] = role === 'target' ? [r.dst, r.src] : [r.src, r.dst]
          return (
            <div key={`${selKey(r.src)}>${selKey(r.dst)}|${r.ports}`} className="grant-row">
              <span className="port-badge">{portLabel(r.ports, t)}</span>
              <span className="grant-arrow">{role === 'target' ? '←' : '→'}</span>
              <span className="ent-chips">
                <span className="ent-chip ent-chip-ro">{selLabel(other, nodes, t)}</span>
                <span className="muted small">{t('общее правило для «{who}»', { who: selLabel(own, nodes, t) })}</span>
              </span>
            </div>
          )
        })}
        <p className="muted small">{t('Общие правила меняются в разделе «Доступы».')}</p>
      </>
    )

  async function doExpire() {
    if (!window.confirm(t('Отозвать ключ ноды «{name}»? Она отключится и не подключится обратно, пока её не переподключить заново.', { name: node.name }))) return
    try {
      await expireNode(node.id)
      onChanged()
    } catch (err) {
      handle(err)
    }
  }

  return (
    <div className={`node-detail${embedded ? ' node-detail-embedded' : ''}`}>
      <button type="button" className="linklike detail-back" onClick={onBack}>
        ← {t('Ноды')}
      </button>

      {/* шапка ноды */}
      <div className="page-head">
        <h2 className="detail-title">
          <span className={`dot ${node.online ? 'dot-ok' : 'dot-unknown'}`} />
          <CountryFlag code={node.country} />
          <span className="node-detail-name">{node.name || t('без имени')}</span>
          <span className={node.online ? 'pill-ok' : 'pill-warn'}>
            {node.online ? t('онлайн') : t('оффлайн')}
          </span>
          {node.admin && <span className="pill-admin">{t('админ')}</span>}
          {node.is_exit_node && <span className="pill-ok">exit</span>}
          {node.key_expired && <span className="pill-warn">{t('Ключ истёк')}</span>}
          {/* нода что-то анонсирует, но это не одобрено — даём одобрить в один клик */}
          {(node.advertises_exit_node && !node.is_exit_node) ||
          node.available_routes.some(
            (r) => !EXIT_CIDRS.includes(r) && !node.approved_routes.includes(r),
          ) ? (
            <button
              className="pill-warn pill-action"
              title={t('Одобрить маршруты')}
              onClick={() => setRoutesOpen(true)}
            >
              {t('маршруты ожидают')}
            </button>
          ) : null}
        </h2>
        <div className="page-head-actions">
          <button className="ghost" onClick={() => setEditOpen(true)}>
            {t('Изменить')}
          </button>
          <Menu
            className="ghost icon-btn"
            caret={false}
            title={t('Ещё')}
            label={<span className="menu-gear">⋯</span>}
            items={[
              { label: t('Маршруты'), onClick: () => setRoutesOpen(true) },
              { label: t('Переподключить'), onClick: () => setReconnectOpen(true) },
              { label: t('Отозвать ключ'), onClick: doExpire },
              { divider: true },
              { label: t('Удалить'), danger: true, onClick: onDelete },
            ]}
          />
        </div>
      </div>

      {/* id занят другой машиной: правки ждут принятия */}
      {node.reused && (
        <ReusedBanner nodes={[node]} onAccepted={onChanged} onUnauthorized={onUnauthorized} />
      )}

      {/* инфо: компактная сетка «ярлык сверху — значение снизу».
          Вертикальный список label-слева/значение-справа читался «зигзагом»
          и растягивал карточку на пол-экрана. */}
      <div className="card detail-info">
        <div className="spec-grid">
          {node.description && (
            <div className="spec-cell spec-wide">
              <span className="spec-label">{t('Описание')}</span>
              <span className="spec-value">{node.description}</span>
            </div>
          )}

          {(node.force_exit || node.exit_gateway || node.exit_via.length > 0) && (
            <div className="spec-cell spec-wide">
              <span className="spec-label">{t('Выход в интернет')}</span>
              <span className="spec-value">
                {node.force_exit ? (
                  <span className="pill-warn" title={t('Весь трафик этой ноды принудительно через шлюз (exit-node)')}>
                    {t('весь трафик через {gw} (принудительно)').replace(
                      '{gw}',
                      nodes.find((n) => n.id === node.force_exit)?.name || node.force_exit,
                    )}
                  </span>
                ) : node.exit_gateway ? (
                  <span className="pill-ok">{t('Шлюз выхода в интернет')}</span>
                ) : (
                  <span className="muted small">
                    {t('через шлюзы: {list}').replace(
                      '{list}',
                      node.exit_via
                        .map((id) => nodes.find((n) => n.id === id)?.name || id)
                        .join(', '),
                    )}
                  </span>
                )}
              </span>
            </div>
          )}

          <div className="spec-cell">
            <span className="spec-label">IP</span>
            <span className="spec-value">
              {/* см. NodesPage: наружу показываем только IPv4 — по IPv6-адресу
                  ноды доступ не даст ни одно правило панели */}
              {node.ip_addresses
                .filter((ip) => !ip.includes(':'))
                .map((ip) => (
                  <button
                    key={ip}
                    type="button"
                    className="chip chip-copy"
                    title={t('Скопировать IP')}
                    onClick={() => copyValue(ip, `ip:${ip}`)}
                  >
                    {copied === `ip:${ip}` ? t('Скопировано ✓') : ip}
                  </button>
                ))}
              {nameWithIp && (
                <button
                  type="button"
                  className="chip chip-copy"
                  title={t('Скопировать «имя (IP)»')}
                  onClick={() => copyValue(nameWithIp, 'nameip')}
                >
                  {copied === 'nameip' ? t('Скопировано ✓') : t('имя + IP')}
                </button>
              )}
            </span>
          </div>

          {node.os && (
            <div className="spec-cell">
              <span className="spec-label">{t('Система')}</span>
              <span className="spec-value spec-os">
                <OsIcon os={node.os} />
                <span>{node.os}</span>
                {node.arch && <span className="spec-note spec-mono">{node.arch}</span>}
                {node.container && <span className="spec-note">{t('контейнер')}</span>}
              </span>
            </div>
          )}

          {node.client_version && (
            <div className="spec-cell">
              <span className="spec-label">{t('Клиент Tailscale')}</span>
              <span className="spec-value spec-mono">{node.client_version}</span>
            </div>
          )}

          {node.endpoint && (
            <div className="spec-cell">
              <span className="spec-label">{t('Виден с адреса')}</span>
              <span className="spec-value">
                <span className="spec-mono">{node.endpoint}</span>
                <span className="spec-note">
                  {node.direct_ok ? t('прямое соединение') : t('только через DERP')}
                </span>
              </span>
            </div>
          )}

          <div className="spec-cell">
            <span className="spec-label">{t('Добавлена')}</span>
            <span className="spec-value">{fmt(node.created_at, lang)}</span>
          </div>

          {!node.online && (
            <div className="spec-cell">
              <span className="spec-label">{t('Была в сети')}</span>
              <span className="spec-value">{fmt(node.last_seen, lang)}</span>
            </div>
          )}

          {agent && (
            <div className="spec-cell">
              <span className="spec-label">{t('Агент')}</span>
              <span className="spec-value agent-line">
                {!agent.installed ? (
                  <>
                    <span className="spec-note">
                      {agent.polling_only
                        ? t('ходит по токену, но настройки не применяет')
                        : t('не установлен')}
                    </span>
                    <button className="ghost small" onClick={() => setRoutesOpen(true)}>
                      {t('Поставить')}
                    </button>
                  </>
                ) : agent.script_current ? (
                  <span className="spec-note">
                    {t('работает, настройки применяются')}
                  </span>
                ) : (
                  <>
                    <span className="spec-note">{t('от прошлого релиза')}</span>
                    <button
                      className="ghost small"
                      onClick={upgradeAgent}
                      disabled={agentBusy}
                    >
                      {agentBusy ? t('Отправляем…') : t('Обновить агента')}
                    </button>
                  </>
                )}
                {agentMsg && <span className="muted small">{agentMsg}</span>}
              </span>
            </div>
          )}

          <div className="spec-cell">
            <span className="spec-label">{t('Срок ключа')}</span>
            <span className="spec-value">
              {node.expiry ? fmt(node.expiry, lang) : <span className="spec-note">{t('не истекает')}</span>}
            </span>
          </div>

          {node.tags.length > 0 && (
            <div className="spec-cell">
              <span className="spec-label">{t('Теги')}</span>
              <span className="spec-value">
                {node.tags.map((tg) => (
                  <span key={tg} className="tag-chip">
                    {tg}
                  </span>
                ))}
              </span>
            </div>
          )}

          {node.subnet_routes.length > 0 && (
            <div className="spec-cell">
              <span className="spec-label">{t('Маршруты')}</span>
              <span className="spec-value">
                {node.subnet_routes.map((r) => (
                  <span key={r} className="tag-chip">
                    {r}
                  </span>
                ))}
              </span>
            </div>
          )}
        </div>
      </div>

      {/* ДОСТУП — редактируется прямо здесь */}
      <div className="card">
        <div className="access-block-head">
          <h3>{t('Доступ')}</h3>
          <button className="ghost small" onClick={() => setCheckOpen(true)}>
            {t('Проверить доступ')}
          </button>
        </div>
        {error && <p className="form-error">{error}</p>}
        {rulesError && <p className="form-error" role="alert">{rulesError}</p>}
        {node.admin && (
          <>
            <p className="muted small access-admin-note">
              {t('Админ-устройство: полный доступ ко всем серверам. Подключиться к нему нельзя.')}
            </p>
            {node.ip_addresses.find((ip) => !ip.includes(':')) && (
              <p className="muted small">
                {t('IP для вайтлиста на серверах:')}{' '}
                <code className="code-inline">
                  {node.ip_addresses.find((ip) => !ip.includes(':'))}
                </code>{' '}
                {t('— он стабилен, пока нода существует.')}
              </p>
            )}
          </>
        )}
        {rules === null ? (
          rulesLoading || saving ? (
            <p className="muted small">{t('загрузка…')}</p>
          ) : (
            <button className="ghost small" onClick={reloadRules}>{t('Обновить')}</button>
          )
        ) : (
          <>
            <div className="access-block">
              <div className="access-block-head">
                <h4>{t('Кто может подключаться сюда')}</h4>
                {/* Устройство не может быть целью: в Tailscale грант делает стороны
                    взаимно видимыми, поэтому такое правило означало бы, что устройства
                    видят друг друга. Движок его всё равно отбросит — не показываем кнопку. */}
                {!node.admin && node.kind === 'server' && (
                  <button className="ghost small" onClick={() => setAddRole('target')} disabled={saving || rulesLoading}>
                    {t('+ Разрешить')}
                  </button>
                )}
              </div>
              {node.admin ? (
                <p className="muted small">{t('никто — админ недостижим')}</p>
              ) : node.kind !== 'server' ? (
                <p className="muted small">
                  {t('никто — к устройствам подключаться нельзя, они не видят друг друга')}
                </p>
              ) : null}
              {admins.length > 0 && (
                <div className="grant-row">
                  <span className="port-badge">{t('всё')}</span>
                  <span className="grant-arrow">←</span>
                  <span className="ent-chips">
                    {admins.map((n) => (
                      <span key={n.id} className="ent-chip ent-chip-ro">{t('{name} (админ)', { name: n.name })}</span>
                    ))}
                  </span>
                </div>
              )}
              {rules !== null &&
                inRows.length + sharedIn.length + admins.length === 0 &&
                !node.admin &&
                node.kind === 'server' && <p className="muted small">{t('никто (всё запрещено)')}</p>}
              {renderRows(inRows, 'target')}
              {renderShared(sharedIn, 'target')}
            </div>

            <div className="access-block">
              <div className="access-block-head">
                <h4>{t('Куда может ходить эта нода')}</h4>
                <button className="ghost small" onClick={() => setAddRole('source')} disabled={saving || rulesLoading}>
                  {t('+ Разрешить')}
                </button>
              </div>
              {node.admin && (
                <div className="grant-row">
                  <span className="port-badge">{t('всё')}</span>
                  <span className="grant-arrow">→</span>
                  <span className="ent-chip ent-chip-ro">{t('все серверы (админ)')}</span>
                </div>
              )}
              {rules !== null && outRows.length + sharedOut.length + directionsOut.length === 0 && !node.admin && (
                <p className="muted small">{t('никуда (всё запрещено)')}</p>
              )}
              {renderRows(outRows, 'source')}
              {renderShared(sharedOut, 'source')}
              {directionsOut.map((d) => (
                <div key={d.id} className="grant-row">
                  <span className="port-badge">{portLabel(d.ports, t)}</span>
                  <span className="grant-arrow">→</span>
                  <span className="ent-chips">
                    <span className="ent-chip ent-chip-ro">{d.dst}</span>
                    <span className="muted small">
                      {t('направление через «{name}», раздел «Маршрутизация»', {
                        name: nodes.find((n) => n.id === d.via)?.name ?? d.via,
                      })}
                    </span>
                  </span>
                </div>
              ))}
              {dnsLost.length > 0 && (
                <div className="dns-lost">
                  <p className="small">
                    {t(
                      'Имена внутри сети, до цели которых эта нода не дойдет: {names}. Имя заменит ей внешний адрес на недоступный, и сервис пропадет. Разрешите доступ к цели.',
                      { names: dnsLost.map((d) => `${d.name} → ${d.node_name || d.ip}`).join(', ') },
                    )}
                  </p>
                  {dnsLost.some((d) => dnsTargetIsDevice(d, nodes)) && (
                    <p className="small">
                      {t(
                        'Имена {names} ведут на устройства, а доступ к устройствам правилами не выдается. Переведите цель в серверы.',
                        {
                          names: dnsLost
                            .filter((d) => dnsTargetIsDevice(d, nodes))
                            .map((d) => d.name)
                            .join(', '),
                        },
                      )}
                    </p>
                  )}
                  {dnsLost.map((d) => {
                    const target = dnsGrantTarget(d, nodes)
                    return (
                      target && (
                        <button
                          key={d.name}
                          className="ghost small"
                          onClick={() => setDnsGrant(target)}
                          disabled={saving || rulesLoading}
                        >
                          {t('Разрешить доступ к «{name}»', { name: d.name })}
                        </button>
                      )
                    )
                  })}
                </div>
              )}
            </div>
          </>
        )}
      </div>

      {node.is_exit_node && (
        <details className="card node-exit-help">
          <summary>{t('Клиентам: как ходить в интернет через эту exit-ноду')}</summary>
          <p className="muted small">
            {t('Выбор exit-ноды — на стороне клиента. Отдайте это пользователю.')}
          </p>
          <p className="muted small exit-warn">
            {t('Чтобы эта exit-нода появилась у клиента, отметьте её «Шлюзом выхода» на этом сервере и разрешите нужным устройствам (в «Изменить ноду» — здесь же или в карточке устройства). Без этого клиент увидит «No exit node available».')}
          </p>
          <div className="access-block">
            <h4>{t('Linux / macOS (в терминале)')}</h4>
            <pre className="enroll-script">{`# ${t('включить выход через exit-ноду:')}
tailscale set --exit-node=${node.ip_addresses.find((ip) => !ip.includes(':')) ?? node.name} --exit-node-allow-lan-access

# ${t('выключить:')}
tailscale set --exit-node=`}</pre>
          </div>
          <div className="access-block">
            <h4>{t('Windows (PowerShell от администратора)')}</h4>
            {/* Слэши удвоены: в шаблонной строке \T съедается, а \t становится
                табуляцией - человек копировал неработающую команду. */}
            <pre className="enroll-script">{`$ts = "$env:ProgramFiles\\Tailscale\\tailscale.exe"

# ${t('включить выход через exit-ноду:')}
& $ts set --exit-node=${node.ip_addresses.find((ip) => !ip.includes(':')) ?? node.name} --exit-node-allow-lan-access

# ${t('выключить:')}
& $ts set --exit-node=`}</pre>
            <p className="muted small">
              {t('То же самое мышкой: иконка Tailscale в трее → Exit nodes → «{name}»; выключить — «None».', {
                name: node.name,
              })}
            </p>
          </div>
          <p className="muted small">
            {t('Android / iOS: в приложении Tailscale → меню → Exit Node → «{name}»; выключить — пункт «None».', {
              name: node.name,
            })}
          </p>
        </details>
      )}


      {editOpen && (
        <NodeEditModal
          node={node}
          nodes={nodes}
          onClose={() => setEditOpen(false)}
          onSaved={() => {
            setEditOpen(false)
            onChanged()
          }}
          onUnauthorized={onUnauthorized}
        />
      )}
      {routesOpen && (
        <RoutesModal
          node={node}
          onClose={() => setRoutesOpen(false)}
          onSaved={() => {
            setRoutesOpen(false)
            onChanged()
          }}
          onChanged={onChanged}
          onUnauthorized={onUnauthorized}
        />
      )}
      {reconnectOpen && (
        <ReconnectModal
          node={node}
          // нода могла переоформиться (новый id/IP), пока модалка была открыта
          onClose={() => {
            setReconnectOpen(false)
            onChanged()
            if (returned.current) onOpenNode?.(returned.current)
            returned.current = null
          }}
          onDone={(id) => {
            returned.current = id
            onChanged()
          }}
          onUnauthorized={onUnauthorized}
        />
      )}
      {dnsGrant && rules && (
        <GrantModal
          node={dnsGrant}
          role="target"
          nodes={nodes}
          rules={rules}
          initialPicked={[`node:${node.id}`]}
          initialPort="443"
          onUnauthorized={onUnauthorized}
          onClose={() => setDnsGrant(null)}
          onApply={storeRules}
        />
      )}
      {addRole && rules && (
        <GrantModal
          node={node}
          role={addRole}
          nodes={nodes}
          rules={rules}
          onUnauthorized={onUnauthorized}
          onClose={() => setAddRole(null)}
          onApply={storeRules}
        />
      )}
      {editRule && rules && (
        <TermModal
          rule={editRule}
          rules={rules}
          nodes={nodes}
          onClose={() => setEditRule(null)}
          onApply={storeRules}
        />
      )}
      {checkOpen && (
        <AccessCheckModal
          nodes={nodes}
          // к серверу спрашивают «кто дойдет сюда», у устройства - «куда дойдет оно»
          initialSrc={node.kind === 'server' ? '' : node.id}
          initialDst={node.kind === 'server' ? node.id : ''}
          onClose={() => setCheckOpen(false)}
          onUnauthorized={onUnauthorized}
        />
      )}
      {stepUpModal}
    </div>
  )
}
