import { useEffect, useId, useMemo, useState } from 'react'
import { ApiError, type AclRule, type AclSelector, type Node } from './api'
import { parsePorts, replacedTerms, toggleRule } from './aclrules'
import { PORT_OPTS, parseSel, portHint, roleList } from './aclui'
import { useI18n } from './i18n'
import { TermFields, useTerm } from './TermFields'
import { useHostResolution } from './useHostResolution'
import { useModalDismiss } from './useModalDismiss'

// Одна сторона зафиксирована = текущая нода. role='target' — нода-получатель
// (выбираем «кому» разрешить вход), role='source' — нода-источник (выбираем «куда»).
export function GrantModal({
  node,
  role,
  nodes,
  rules,
  onClose,
  onApply,
  onUnauthorized,
  initialPicked,
  initialPort,
}: {
  node: Node
  role: 'target' | 'source'
  nodes: Node[]
  rules: AclRule[]
  onClose: () => void
  // null - сохранено, окно закрываем; иначе текст ошибки, ввод остается
  onApply: (next: AclRule[]) => Promise<string | null>
  onUnauthorized: () => void
  // Заранее отмеченные стороны («node:<id>») и порт: так окно открывается из
  // предупреждения DNS уже с теми, кто до цели не дойдет. Человек всё равно
  // видит выбор и подтверждает его сам.
  initialPicked?: string[]
  initialPort?: string
}) {
  const { t } = useI18n()
  const titleId = useId()
  const { close, resolve } = useHostResolution(onClose)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  useModalDismiss(close, saving)

  const [picked, setPicked] = useState<Set<string>>(() => new Set(initialPicked ?? []))
  const [port, setPort] = useState(initialPort ?? '22')
  const [customPort, setCustomPort] = useState('')
  const [search, setSearch] = useState('')
  // назначение по IP/подсети/сайту (только для «куда ходит», role='source')
  const [dest, setDest] = useState('')
  const [busy, setBusy] = useState(false)
  const [destErr, setDestErr] = useState<string | null>(null)
  const [portTouched, setPortTouched] = useState(false)
  const term = useTerm()

  // для IP/подсети разумный порт по умолчанию — «любой» (а не SSH:22), пока
  // пользователь сам не выбрал порт. Порт один на всю выдачу: отмечены и
  // серверы - оставляем прежний, иначе им молча открылись бы все порты.
  const onlyDest = !!dest.trim() && picked.size === 0
  useEffect(() => {
    if (!portTouched) setPort(onlyDest ? '*' : (initialPort ?? '22'))
  }, [onlyDest, portTouched, initialPort])

  const options = useMemo(() => {
    // role='target' (кто сюда) — любые ноды/юзеры; role='source' (куда) — только серверы
    const others = nodes.filter(
      (n) => n.id !== node.id && (role === 'target' || n.kind === 'server'),
    )
    const opts: {
      key: string
      label: string
      kind: AclSelector['kind']
      admin?: boolean
    }[] = []
    if (role === 'target') {
    }
    for (const r of roleList(nodes)) opts.push({ key: `tag:${r}`, label: `#${r}`, kind: 'tag' })
    for (const n of others)
      opts.push({ key: `node:${n.id}`, label: n.name, kind: 'node', admin: n.admin })
    // источник (кто сюда) может быть «любой»; назначение (куда) — «все серверы».
    // Выход в интернет здесь НЕ задаётся: он настраивается в самой ноде («Изменить
    // ноду» → «Выход в интернет через»), чтобы быть в одном месте, а не дублироваться.
    if (role === 'target') {
      opts.push({ key: 'any:', label: t('Любой (кто угодно)'), kind: 'any' })
    } else {
      opts.push({ key: 'servers:', label: t('Все серверы'), kind: 'servers' })
    }
    const q = search.trim().toLowerCase()
    return q ? opts.filter((o) => o.label.toLowerCase().includes(q)) : opts
  }, [nodes, node.id, role, search, t])

  function toggle(key: string) {
    setPicked((prev) => {
      const next = new Set(prev)
      next.has(key) ? next.delete(key) : next.add(key)
      return next
    })
  }

  const portVal = port === 'custom' ? (parsePorts(customPort) ?? '') : port
  const hasDest = role === 'source' && !!dest.trim()
  const termVal = term.value()
  const canApply = (picked.size > 0 || hasDest) && !!portVal && !!termVal && !busy
  const self: AclSelector = { kind: 'node', value: node.id }
  const pairs = [...picked].map((pk): [AclSelector, AclSelector] =>
    role === 'target' ? [parseSel(pk), self] : [self, parseSel(pk)],
  )
  // введенный адрес или подсеть; сайт в IP еще не разрешен, о нем не предупреждаем
  if (hasDest) pairs.push([self, { kind: 'cidr', value: dest.trim() }])
  const replaced = termVal ? replacedTerms(rules, pairs, portVal, termVal.expires_at) : 0

  async function apply() {
    const chosen = term.value()
    if (!canApply || !chosen) return
    setBusy(true)
    setDestErr(null)
    setError(null)
    try {
      let next = rules
      for (const [src, dst] of pairs) {
        if (dst.kind === 'cidr') continue // адрес добавляем ниже, после проверки
        if (src.kind === 'node' && dst.kind === 'node' && src.value === dst.value) continue
        next = toggleRule(next, src, dst, portVal, true, chosen)
      }
      // назначение по IP/подсети/сайту: резолвим (сайт → IP), пиним каждый IP
      if (hasDest) {
        const r = await resolve(dest.trim())
        if (r === undefined) return
        if (!r.ips.length) {
          setDestErr((r.note && t(r.note)) || t('Не удалось разрешить адрес'))
          return
        }
        for (const ip of r.ips) {
          next = toggleRule(next, self, { kind: 'cidr', value: ip }, portVal, true, chosen)
        }
      }
      setSaving(true)
      const failed = await onApply(next)
      if (failed === null) onClose()
      else setError(failed)
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setDestErr(err instanceof Error ? err.message : t('Не удалось разрешить адрес'))
    } finally {
      setSaving(false)
      setBusy(false)
    }
  }

  return (
    <div className="modal-backdrop">
      <div
        className="card modal grant-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="clients-head">
          <h3 id={titleId}>
            {role === 'target'
              ? t('Разрешить доступ к «{name}»', { name: node.name })
              : t('Куда может ходить «{name}»', { name: node.name })}
          </h3>
          <button className="ghost" onClick={close} disabled={saving}>
            {t('Закрыть')}
          </button>
        </div>

        <div className="grant-one">
          <div className="grant-col-title">{role === 'target' ? t('Кому разрешить') : t('На какие сервера')}</div>
          <input
            className="search-box"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={role === 'target' ? t('поиск…') : t('поиск сервера…')}
            aria-label={role === 'target' ? t('поиск…') : t('поиск сервера…')}
          />
          <div className="pick-list">
            {options.map((o) => (
              <label key={o.key} className="pick-row">
                <input type="checkbox" checked={picked.has(o.key)} onChange={() => toggle(o.key)} />
                <span className={`ent-dot ent-${o.kind}`} />
                <span className="pick-label">{o.label}</span>
                {o.admin && <span className="pill-admin">{t('админ')}</span>}
              </label>
            ))}
          </div>
        </div>

        <div className="grant-port">
          <span className="muted small">{t('По порту')}</span>
          <select
            className="select"
            aria-label={t('По порту')}
            value={port}
            onChange={(e) => {
              setPort(e.target.value)
              setPortTouched(true)
            }}
          >
            {/* подписи пресетов - ключи словаря: «любой порт» иначе шел без перевода */}
            {PORT_OPTS.map(([v, label]) => (
              <option key={v} value={v}>
                {t(label)}
              </option>
            ))}
            <option value="custom">{t('Свой…')}</option>
          </select>
          {port === 'custom' && (
            <input
              className="port-custom"
              aria-label={t('Свой порт')}
              value={customPort}
              onChange={(e) => setCustomPort(e.target.value)}
              placeholder="5430"
            />
          )}
          {port === 'custom' && customPort.trim() && (
            <span className="muted small port-hint">{portHint(customPort, t)}</span>
          )}
        </div>

        {role === 'source' && (
          <label className="field grant-dest">
            <span>{t('…или IP / подсеть / сайт')}</span>
            <input
              value={dest}
              onChange={(e) => setDest(e.target.value)}
              placeholder={t('например, 10.0.0.0/8 или service.example.com')}
            />
            <span className="muted small">
              {t('IP/подсеть — прямой доступ к этим адресам в тайлнете (напр. subnet-маршрут, конкретный хост). Сайт резолвится в IP. Обычный выход в интернет так НЕ настраивается — для него в «Изменить ноду» есть «Выход в интернет через».')}
            </span>
            {destErr && <span className="form-error">{destErr}</span>}
          </label>
        )}

        <TermFields term={term} dsts={pairs.map(([, dst]) => dst)} nodes={nodes} />
        {replaced > 0 && (
          <p className="muted small grant-note grant-warn">
            {t('Доступ на этот порт здесь уже выдан (пар: {n}) - срок у него станет новым.', { n: replaced })}
          </p>
        )}

        {error && <p className="form-error" role="alert">{error}</p>}
        <div className="modal-actions">
          <button className="ghost" onClick={close} disabled={saving}>
            {t('Отмена')}
          </button>
          <button onClick={apply} disabled={!canApply}>
            {busy ? t('…') : t('Разрешить')}
          </button>
        </div>
      </div>
    </div>
  )
}
