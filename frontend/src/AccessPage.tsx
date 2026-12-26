import { useCallback, useEffect, useMemo, useState } from 'react'
import { AccessCheckModal } from './AccessCheckModal'
import { ApiError, getDirections, listNodes, type AclRule, type AclSelector, type Node } from './api'
import { selKey, toggleRule } from './aclrules'
import { groupGrants, portLabel, selLabel } from './aclui'
import { BulkGrantModal } from './BulkGrantModal'
import { useI18n } from './i18n'
import { RuleChip } from './RuleChip'
import { TermModal } from './TermModal'
import { useAclRules } from './useAclRules'

type Lens = 'who' | 'server'
type Tr = (s: string, p?: Record<string, string | number>) => string

function kindWord(sel: AclSelector, t: Tr) {
  return sel.kind === 'node' ? t('нода') : t('все')
}

function entityLabel(sel: AclSelector, nodes: Node[], t: Tr) {
  return selLabel(sel, nodes, t)
}

// Обзор всех выдач + массовая выдача. Точечно правится доступ внутри ноды.
export function AccessPage({ onUnauthorized }: { onUnauthorized: () => void }) {
  const { t } = useI18n()
  const { rules, loading, saving, error, reload, save, store, stepUpModal } = useAclRules(onUnauthorized)
  const [nodes, setNodes] = useState<Node[]>([])
  // без списка нод выдачи показываются голыми id - об этом надо сказать, а 401
  // должен выкидывать на вход, как на остальных страницах
  const [nodesErr, setNodesErr] = useState<string | null>(null)
  const [lens, setLens] = useState<Lens>('who')
  const [addOpen, setAddOpen] = useState(false)
  const [checkOpen, setCheckOpen] = useState(false)
  const [editRule, setEditRule] = useState<AclRule | null>(null)

  // Направления открывают доступ сами, в этом списке их нет
  const [directions, setDirections] = useState(0)

  const loadNodes = useCallback(() => {
    getDirections()
      .then((r) => setDirections(r.directions.filter((d) => d.ips.length).length))
      .catch(() => {})
    listNodes()
      .then((next) => {
        setNodes(next)
        setNodesErr(null)
      })
      .catch((err) => {
        if (err instanceof ApiError && err.status === 401) onUnauthorized()
        else setNodesErr(err instanceof Error ? err.message : t('Ошибка'))
      })
  }, [onUnauthorized, t])

  // Правила перечитываются и сами (отказ «изменились в другом окне», вышел срок).
  // Ноды читаем вместе с ними: добавленная в другом окне иначе была бы «удалённой».
  useEffect(() => {
    loadNodes()
  }, [loadNodes, rules])

  const busy = loading || saving
  const grants = useMemo(() => (rules ? groupGrants(rules, lens) : []), [rules, lens])

  return (
    <>
      <div className="page-head">
        <h2>{t('Доступы')}</h2>
        <div className="page-head-actions">
          <button className="ghost" disabled={busy} onClick={() => {
            loadNodes()
            void reload()
          }}>
            {t('Обновить')}
          </button>
          <button className="ghost" disabled={!nodes.length} onClick={() => setCheckOpen(true)}>
            {t('Проверить доступ')}
          </button>
          <button onClick={() => setAddOpen(true)} disabled={busy || rules === null}>
            {t('+ Выдать доступ')}
          </button>
        </div>
      </div>

      <div className="grid-toggle access-lens">
        <button className={lens === 'who' ? 'seg-active' : ''} aria-pressed={lens === 'who'} onClick={() => setLens('who')}>
          {t('По кому')}
        </button>
        <button className={lens === 'server' ? 'seg-active' : ''} aria-pressed={lens === 'server'} onClick={() => setLens('server')}>
          {t('По серверам')}
        </button>
      </div>
      <p className="muted small access-hint">
        {t('Убрать доступ — крестиком на нужном чипе, срок и заметка — нажатием на него. Выдать сразу нескольким — кнопкой выше; точечно — внутри карточки ноды.')}
      </p>
      {error && <p className="form-error" role="alert">{error}</p>}
      {nodesErr && (
        <p className="form-error" role="alert">
          {t('Не удалось загрузить список нод: {error}', { error: nodesErr })}
        </p>
      )}

      {directions > 0 && (
        <p className="muted small access-hint">
          {t('Кроме этого списка, доступ к внешним адресам дают направления ({n}) - они в разделе «Маршрутизация».', { n: directions })}
        </p>
      )}

      {rules === null ? (
        loading && <p className="muted">{t('загрузка…')}</p>
      ) : grants.length === 0 ? (
        <div className="card">
          <div className="empty-state">
            <span className="empty-emoji">🔒</span>
            <h3>{t('Доступов пока нет')}</h3>
            <p>
              {directions > 0
                ? t('Между нодами всё запрещено. Нажмите «Выдать доступ», чтобы разрешить первую связь.')
                : t('Всё запрещено. Нажмите «Выдать доступ», чтобы разрешить первую связь.')}
            </p>
            <button disabled={busy} onClick={() => setAddOpen(true)}>{t('+ Выдать доступ')}</button>
          </div>
        </div>
      ) : (
        <div className="grant-list">
          {grants.map((g) => (
            <div key={`${g.entity.kind}:${g.entity.value}`} className="card grant-card">
              <div className="grant-head">
                <span className={`ent-dot ent-${g.entity.kind}`} />
                <span className="grant-name">{entityLabel(g.entity, nodes, t)}</span>
                <span className="muted small">{kindWord(g.entity, t)}</span>
              </div>
              {g.rows.map((row) => (
                <div key={row.port} className="grant-row">
                  <span className="port-badge">{portLabel(row.port, t)}</span>
                  <span className="grant-arrow">{lens === 'who' ? '→' : '←'}</span>
                  <span className="ent-chips">
                    {row.others.map(({ sel, rule }) => (
                      <RuleChip
                        key={selKey(sel)}
                        sel={sel}
                        rule={rule}
                        nodes={nodes}
                        disabled={busy}
                        onEdit={() => setEditRule(rule)}
                        onRemove={() => save(toggleRule(rules, rule.src, rule.dst, rule.ports, false))}
                      />
                    ))}
                  </span>
                </div>
              ))}
            </div>
          ))}
        </div>
      )}

      {addOpen && rules && (
        <BulkGrantModal
          nodes={nodes}
          rules={rules}
          onUnauthorized={onUnauthorized}
          onClose={() => setAddOpen(false)}
          onApply={store}
        />
      )}
      {editRule && rules && (
        <TermModal
          rule={editRule}
          rules={rules}
          nodes={nodes}
          onClose={() => setEditRule(null)}
          onApply={store}
        />
      )}
      {checkOpen && (
        <AccessCheckModal
          nodes={nodes}
          onClose={() => setCheckOpen(false)}
          onUnauthorized={onUnauthorized}
        />
      )}
      {stepUpModal}
    </>
  )
}
