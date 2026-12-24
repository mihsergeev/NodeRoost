import { useState } from 'react'
import { serverNow, type AclSelector, type Node } from './api'
import { TERM_OPTS, sessionsOutlive, termExpiry, toLocalInput, type RuleTerm } from './aclrules'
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
    const expires = untouched ? initial!.expires_at : termExpiry(choice, custom, serverNow())
    return expires === null ? null : { expires_at: expires, note: note.trim() }
  }
  return { choice, setChoice, custom, setCustom, note, setNote, value }
}

export function TermFields({
  term,
  dsts,
  nodes,
}: {
  term: ReturnType<typeof useTerm>
  dsts: AclSelector[]
  nodes: Node[]
}) {
  const { t } = useI18n()
  const outlive = sessionsOutlive(dsts, nodes)
  const names = outlive.servers.slice(0, 5).join(', ')
  const more = outlive.servers.length - 5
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
      {term.choice && !invalid && outlive.cut && (
        <p className="muted small term-hint">
          {t('Открытые соединения с программами на самом сервере агент оборвет примерно за минуту, с контейнерами - нет.')}
        </p>
      )}
      {term.choice && !invalid && outlive.servers.length > 0 && (
        <p className="muted small term-hint grant-warn">
          {t('Новые подключения закроются везде, а уже открытые на этих серверах останутся: {names}. Чтобы они обрывались, поставьте или обновите там агента.', {
            names: more > 0 ? `${names} ${t('и еще {n}', { n: more })}` : names,
          })}
        </p>
      )}
      {term.choice && !invalid && outlive.behind && (
        <p className="muted small term-hint grant-warn">
          {t('Уже открытые соединения с адресами за нодой не обрываются.')}
        </p>
      )}
    </div>
  )
}
