import { useCallback, useEffect, useId, useRef, useState } from 'react'
import {
  ApiError,
  getAudit,
  getAuditDays,
  getHeadscaleLogs,
  getSummary,
  setAuditDays,
  type AuditEntry,
  type HeadscaleLogs,
  type Summary,
} from './api'
import { auditDetail } from './auditText'
import { useI18n } from './i18n'
import { StepUpCancelled, useStepUp } from './StepUpModal'
import { useModalDismiss } from './useModalDismiss'

type Tab = 'summary' | 'audit' | 'hs'

const ACTIONS: Record<string, string> = {
  login_ok: 'Вход',
  login_blocked: 'Вход заблокирован',
  password_change: 'Смена пароля',
  node_enroll: 'Добавлена нода',
  invite_revoke: 'Приглашение отозвано',
  node_rename: 'Переименована нода',
  node_tags: 'Роли/теги ноды',
  node_meta: 'Изменена нода',
  node_description: 'Описание ноды',
  node_chown: 'Смена владельца',
  node_routes: 'Маршруты ноды',
  node_expire: 'Истёк ключ ноды',
  node_accept: 'Машина принята',
  node_delete: 'Удалена нода',
  node_refs_cleanup: 'Сняты ссылки на удаленную ноду',
  node_refs_held: 'Ссылки на исчезнувшие ноды оставлены',
  node_refs_forget: 'Сняты настройки пропавшей ноды',
  node_id_reused: 'id ноды занят другой машиной',
  acl_rules_set: 'Изменён доступ',
  acl_rule_expired: 'Срок доступа вышел',
  session_cut: 'Обрыв соединения без доступа',
  session_cut_failed: 'Соединение без доступа не оборвалось',
  policy_set: 'Изменена политика',
  dns_update: 'Изменён DNS',
  apikey_create: 'Создан API-ключ',
  apikey_expire: 'Истёк API-ключ',
  user_create: 'Создан пользователь',
  user_rename: 'Переименован пользователь',
  user_delete: 'Удалён пользователь',
  preauthkey_expire: 'Истёк ключ подключения',
  backup_run: 'Бэкап',
  backup_download: 'Скачан бэкап',
  login_fail: 'Неверный пароль',
  login_2fa_fail: 'Неверный код 2FA',
  login_lockout: 'Вход заблокирован после неудач',
  stepup_ok: 'Подтверждение паролем',
  stepup_lockout: 'Подтверждение заблокировано после неудач',
  branding_update: 'Изменено название',
  logout: 'Выход',
  audit_days: 'Срок хранения журнала',
  admin_reset: 'Аварийный сброс пароля',
  admin_bootstrap: 'Заведен администратор из .env',
  '2fa_setup': 'Настройка 2FA',
  '2fa_enable': 'Включена 2FA',
  '2fa_disable': 'Выключена 2FA',
  device_trusted: 'Устройство запомнено',
  device_forget: 'Устройство забыто',
  device_forget_all: 'Все устройства забыты',
  trusted_days: 'Срок доверия устройствам',
  alerts_update: 'Изменены алерты',
  alerts_test: 'Проверка алертов',
  ca_rotate: 'Перевыпущен корень CA',
  ca_auto: 'Корень CA на нодах',
  agent_set: 'Настройки агента',
  agent_update: 'Обновление агента',
  agent_update_all: 'Обновление всех агентов',
  agent_setup_show: 'Показана команда агента',
  agent_token_reissue: 'Новый токен агента',
  node_reconnect: 'Переподключение ноды',
  node_exit_clients: 'Клиенты шлюза выхода',
  direction_add: 'Добавлено направление',
  direction_del: 'Удалено направление',
  direction_refresh: 'Обновлены направления',
  dns_records_set: 'Изменены имена в сети',
  network_update: 'Изменена сеть',
  ts_mirror: 'Зеркало пакетов Tailscale',
  ts_version_set: 'Версия Tailscale',
  backup_config: 'Настройки бэкапа',
}

// срок хранения журнала, дней; 0 - всегда
const KEEP_DAYS = [30, 90, 180, 365, 1095, 0]

function fmt(iso: string | null, lang: string): string {
  if (!iso) return '—'
  const d = new Date(iso)
  return `${d.toLocaleDateString(lang)} ${d.toLocaleTimeString(lang)}`
}

export function LogsModal({
  onClose,
  onUnauthorized,
}: {
  onClose: () => void
  onUnauthorized: () => void
}) {
  const { t, lang } = useI18n()
  const titleId = useId()
  useModalDismiss(onClose)
  const [tab, setTab] = useState<Tab>('summary')
  const [audit, setAudit] = useState<AuditEntry[] | null>(null)
  const [days, setDays] = useState<number | null>(null)
  const [daysBusy, setDaysBusy] = useState(false)
  const stepUp = useStepUp(onUnauthorized)
  const [hs, setHs] = useState<HeadscaleLogs | null>(null)
  const [summary, setSummary] = useState<Summary | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Поколение запроса: busy и error общие на все вкладки, и медленный ответ
  // прежней вкладки (логи headscale) снимал «загрузку» или ставил свою ошибку
  // уже на новой. Применяем только ответ последнего запроса.
  const loadSeq = useRef(0)

  const load = useCallback(
    async (which: Tab) => {
      const seq = ++loadSeq.current
      const current = () => seq === loadSeq.current
      setBusy(true)
      setError(null)
      try {
        if (which === 'audit') {
          const next = await getAudit()
          if (current()) setAudit(next)
          const keep = await getAuditDays()
          if (current()) setDays(keep.days)
        } else if (which === 'hs') {
          const next = await getHeadscaleLogs()
          if (current()) setHs(next)
        } else {
          const next = await getSummary()
          if (current()) setSummary(next)
        }
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) onUnauthorized()
        else if (current()) setError(err instanceof Error ? err.message : t('Ошибка'))
      } finally {
        if (current()) setBusy(false)
      }
    },
    [onUnauthorized, t],
  )

  useEffect(() => {
    load(tab)
  }, [tab, load])

  async function saveDays(next: number) {
    const shorter = next > 0 && (!days || next < days)
    if (
      shorter &&
      !window.confirm(t('Записи старше {days} дней будут удалены без возможности вернуть. Продолжить?', { days: next }))
    )
      return
    setDaysBusy(true)
    setError(null)
    try {
      const saved = await stepUp.run(
        {
          title: t('Срок хранения журнала'),
          hint: t('Старые записи журнала будут удалены. Подтвердите паролем.'),
          action: t('Сохранить'),
        },
        () => setAuditDays(next),
      )
      setDays(saved.days)
      await load('audit')
    } catch (err) {
      if (err instanceof StepUpCancelled) return
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else setError(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      setDaysBusy(false)
    }
  }

  const sumRows: [string, string][] = summary
    ? [
        [t('Версия панели'), summary.panel_version || '—'],
        [t('control-сервер'), summary.headscale_url || '—'],
        ['headscale', summary.headscale_ok ? t('доступен') : t('недоступен')],
        ['MagicDNS', summary.magic_dns ? t('вкл') : t('выкл')],
        [t('Базовый домен'), summary.base_domain || '—'],
        [t('DNS-серверы'), summary.nameservers.join(', ') || '—'],
        ['DERP', summary.derp_embedded ? t('встроенный') : '—'],
        [
          t('Ноды'),
          summary.headscale_ok
            ? t('{total} · серверов {s} · устройств {d} · онлайн {o}', {
                total: summary.nodes_total,
                s: summary.servers,
                d: summary.devices,
                o: summary.online,
              })
            : '—',
        ],
        [
          t('Последний бэкап'),
          summary.last_backup ? `${summary.last_backup} (${fmt(summary.last_backup_at, lang)})` : '—',
        ],
      ]
    : []

  return (
    <>
    <div className="modal-backdrop">
      <div
        className="card modal modal-wide"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="clients-head">
          <h3 id={titleId}>{t('Журнал и диагностика')}</h3>
          <button className="ghost" onClick={onClose}>
            {t('Закрыть')}
          </button>
        </div>

        <div className="grid-toggle logs-tabs">
          <button className={tab === 'summary' ? 'seg-active' : ''} aria-pressed={tab === 'summary'} onClick={() => setTab('summary')}>
            {t('Сводка')}
          </button>
          <button className={tab === 'audit' ? 'seg-active' : ''} aria-pressed={tab === 'audit'} onClick={() => setTab('audit')}>
            {t('Журнал действий')}
          </button>
          <button className={tab === 'hs' ? 'seg-active' : ''} aria-pressed={tab === 'hs'} onClick={() => setTab('hs')}>
            {t('Логи headscale')}
          </button>
        </div>

        {error && <p className="form-error">{error}</p>}

        {tab === 'summary' && (
          <div className="detail-info logs-summary">
            {busy && !summary ? (
              <p className="muted small">{t('загрузка…')}</p>
            ) : (
              sumRows.map(([k, v]) => (
                <div key={k} className="info-row">
                  <span className="muted small">{k}</span>
                  <span>{v}</span>
                </div>
              ))
            )}
          </div>
        )}

        {tab === 'audit' && days !== null && (
          <label className="audit-keep small">
            <span className="muted">{t('Хранить записи')}</span>
            <select className="select" value={days} disabled={daysBusy} onChange={(e) => saveDays(Number(e.target.value))}>
              {(KEEP_DAYS.includes(days) ? KEEP_DAYS : [days, ...KEEP_DAYS]).map((d) => (
                <option key={d} value={d}>{d ? t('{days} дней', { days: d }) : t('всегда')}</option>
              ))}
            </select>
          </label>
        )}

        {tab === 'audit' && (
          <div className="logs-scroll">
            {busy && !audit ? (
              <p className="muted small">{t('загрузка…')}</p>
            ) : !audit ? null : audit.length === 0 ? (
              <p className="muted small">{t('Записей пока нет.')}</p>
            ) : (
              <table className="audit-table">
                <thead>
                  <tr>
                    <th>{t('Время')}</th>
                    <th>{t('Кто')}</th>
                    <th>{t('Действие')}</th>
                    <th>{t('Объект')}</th>
                  </tr>
                </thead>
                <tbody>
                  {audit.map((a, i) => (
                    <tr key={i}>
                      <td className="mono small">{fmt(a.ts, lang)}</td>
                      <td>{a.username || '—'}</td>
                      <td>{ACTIONS[a.action] ? t(ACTIONS[a.action]) : a.action}</td>
                      <td className="muted small">
                        {/* у CA подробность записана на месте цели */}
                        {a.action.startsWith('ca_') ? auditDetail(a.target, lang) : a.target}
                        {a.detail ? (a.target ? ' · ' : '') + auditDetail(a.detail, lang) : ''}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        )}

        {tab === 'hs' && (
          <div>
            <div className="logs-hs-head">
              <button className="ghost small" onClick={() => load('hs')} disabled={busy}>
                {busy ? t('Собираю…') : t('Обновить')}
              </button>
              {hs?.available && hs.note && <span className="muted small">{t(hs.note)}</span>}
            </div>
            {busy && !hs ? (
              <p className="muted small">{t('Собираю логи headscale (до ~5 c)…')}</p>
            ) : hs && !hs.available ? (
              <p className="muted small">{t(hs.note)}</p>
            ) : (
              hs && <pre className="enroll-script logs-hs">{hs.text}</pre>
            )}
          </div>
        )}
      </div>
    </div>
    {stepUp.modal}
    </>
  )
}
