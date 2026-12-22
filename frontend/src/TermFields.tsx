import { useState } from 'react'
import { TERM_OPTS, termExpiry, toLocalInput, type RuleTerm } from './aclrules'
import { useI18n } from './i18n'

// Срок и заметка: состояние полей. initial - правка уже выданного доступа.
export function useTerm(initial?: RuleTerm) {
  const [choice, setChoice] = useState(initial?.expires_at ? 'custom' : '')
  const [custom, setCustom] = useState(
    initial?.expires_at ? toLocalInput(initial.expires_at) : '',
  )
  const [note, setNote] = useState(initial?.note ?? '')
  // Дату не трогали - отдаем прежний срок как есть: поле показывает минуты, и
  // сохранение одной заметки иначе сдвигало бы срок на секунды.
  const untouched =
    !!initial?.expires_at && choice === 'custom' && custom === toLocalInput(initial.expires_at)
  // null - срок задан неверно; для пресета считается от текущего момента
  const value = (): RuleTerm | null => {
    const expires = untouched ? initial!.expires_at : termExpiry(choice, custom)
    return expires === null ? null : { expires_at: expires, note: note.trim() }
  }
  return { choice, setChoice, custom, setCustom, note, setNote, value }
}

export function TermFields({ term }: { term: ReturnType<typeof useTerm> }) {
  const { t } = useI18n()
  const invalid = term.choice === 'custom' && !!term.custom && term.value() === null
  return (
    <div className="term-fields">
      <label className="field">
        <span>{t('Срок доступа')}</span>
        <select
          className="select"
          value={term.choice}
          onChange={(e) => term.setChoice(e.target.value)}
        >
          {TERM_OPTS.map(([v, label]) => (
            <option key={v} value={v}>
              {t(label)}
            </option>
          ))}
        </select>
      </label>
      {term.choice === 'custom' && (
        <label className="field">
          <span>{t('Действует до')}</span>
          <input
            type="datetime-local"
            value={term.custom}
            onChange={(e) => term.setCustom(e.target.value)}
          />
        </label>
      )}
      <label className="field term-note">
        <span>{t('Заметка')}</span>
        <input
          value={term.note}
          maxLength={200}
          onChange={(e) => term.setNote(e.target.value)}
          placeholder={t('кому и зачем')}
        />
      </label>
      {invalid && <p className="form-error">{t('Эта дата уже прошла')}</p>}
      {term.choice && !invalid && (
        <p className="muted small term-hint">
          {t('Когда срок выйдет, панель сама снимет доступ.')}
          {/* доступ на сутки и меньше о конце не предупреждает */}
          {!['1', '24'].includes(term.choice) &&
            ` ${t('За сутки придет алерт, если они настроены.')}`}
        </p>
      )}
    </div>
  )
}
