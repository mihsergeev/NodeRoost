import { useEffect, useState } from 'react'
import { serverNow, type AclRule, type AclSelector, type Node } from './api'
import { leftText } from './aclrules'
import { portLabel, selLabel } from './aclui'
import { useI18n } from './i18n'

// Доступ в списке: кто или куда, остаток срока и заметка. Нажатие открывает
// срок и заметку, крестик снимает доступ.
export function RuleChip({
  sel,
  rule,
  nodes,
  disabled,
  onEdit,
  onRemove,
}: {
  sel: AclSelector
  rule: AclRule
  nodes: Node[]
  disabled: boolean
  onEdit: () => void
  onRemove: () => void
}) {
  const { t, lang } = useI18n()
  const [now, setNow] = useState(serverNow)
  const expires = rule.expires_at ?? ''
  useEffect(() => {
    if (!expires) return
    const id = setInterval(() => setNow(serverNow()), 30_000)
    return () => clearInterval(id)
  }, [expires])

  const until = expires ? t('до {date}', { date: new Date(expires).toLocaleString(lang) }) : ''
  const soon = !!expires && Date.parse(expires) - now < 86_400_000
  return (
    <span className="ent-chip">
      <button
        type="button"
        className="chip-main"
        disabled={disabled}
        title={[until, rule.note, t('Срок и заметка')].filter(Boolean).join('\n')}
        onClick={onEdit}
      >
        <span>{selLabel(sel, nodes, t)}</span>
        {expires && (
          <span className={`chip-term${soon ? ' chip-term-soon' : ''}`}>{leftText(expires, t, now)}</span>
        )}
        {rule.note && <span className="chip-note">{rule.note}</span>}
      </button>
      <button
        type="button"
        className="chip-x"
        disabled={disabled}
        aria-label={t('Убрать доступ')}
        title={t('Убрать доступ')}
        // Крестик рядом с надписью: промах снимал доступ вместе со сроком и заметкой.
        onClick={() => {
          if (
            window.confirm(
              t('Убрать доступ {who} ({port})?', {
                who: `«${selLabel(sel, nodes, t)}»`,
                port: portLabel(rule.ports, t),
              }),
            )
          )
            onRemove()
        }}
      >
        ×
      </button>
    </span>
  )
}
