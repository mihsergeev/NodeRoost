import { useId } from 'react'
import type { AclRule, Node } from './api'
import { hasRule, setRuleTerm } from './aclrules'
import { portLabel, selLabel } from './aclui'
import { useI18n } from './i18n'
import { TermFields, useTerm } from './TermFields'
import { useModalDismiss } from './useModalDismiss'

// Срок и заметка уже выданного доступа.
export function TermModal({
  rule,
  rules,
  nodes,
  onClose,
  onApply,
}: {
  rule: AclRule
  rules: AclRule[]
  nodes: Node[]
  onClose: () => void
  onApply: (next: AclRule[]) => void
}) {
  const { t, lang } = useI18n()
  const titleId = useId()
  useModalDismiss(onClose)
  const term = useTerm({ expires_at: rule.expires_at ?? '', note: rule.note ?? '' })
  const gone = !hasRule(rules, rule)
  const ready = term.value() !== null && !gone

  return (
    <div className="modal-backdrop">
      <div className="card modal" role="dialog" aria-modal="true" aria-labelledby={titleId}>
        <div className="clients-head">
          <h3 id={titleId}>{t('Срок и заметка')}</h3>
          <button className="ghost" onClick={onClose}>
            {t('Закрыть')}
          </button>
        </div>
        <p className="grant-summary">
          {selLabel(rule.src, nodes, t)} → {selLabel(rule.dst, nodes, t)} : {portLabel(rule.ports, t)}
        </p>
        {rule.created_at && (
          <p className="muted small">
            {t('Выдан {date}', { date: new Date(rule.created_at).toLocaleString(lang) })}
          </p>
        )}
        <TermFields term={term} dsts={[rule.dst]} nodes={nodes} />
        {gone && (
          <p className="form-error">{t('Этого доступа уже нет: закончился срок или его сняли.')}</p>
        )}
        <div className="modal-actions">
          <button className="ghost" onClick={onClose}>
            {t('Отмена')}
          </button>
          <button
            disabled={!ready}
            onClick={() => {
              const next = term.value()
              if (next) onApply(setRuleTerm(rules, rule, next))
            }}
          >
            {t('Сохранить')}
          </button>
        </div>
      </div>
    </div>
  )
}
