import { useId, useRef, useState, type FormEvent } from 'react'
import { ApiError, checkAccess, type AccessCheck, type AccessCheckHint, type Node } from './api'
import { portLabel, selLabel } from './aclui'
import { useI18n } from './i18n'
import { useModalDismiss } from './useModalDismiss'

type Tr = (s: string, p?: Record<string, string | number>) => string

const ADDRESS = 'ip'

function hintText(h: AccessCheckHint, t: Tr, port: string, open: string): string {
  const name = h.name
  switch (h.code) {
    case 'no_rule':
      return t('Нет правила: доступ к этой цели не выдан ни на один порт.')
    case 'port_closed':
      return t('Порт {port} закрыт. Открыто: {open}.', { port, open })
    case 'dst_device':
      return t('«{name}» - устройство, а к устройствам доступ не открывают. Сделайте его сервером, если к нему нужно ходить.', { name })
    case 'src_offline':
    case 'dst_offline':
      return t('«{name}» не в сети.', { name })
    case 'reused':
      return t('«{name}» получила id другой машины: выданное самой ноде на нее не действует. Примите машину в карточке ноды.', { name })
    case 'mesh_ip_unknown':
      return t('Это адрес внутри сети, но ни у одной ноды его нет.')
    case 'router_offline':
      return t('Этот адрес раздает «{name}», а она не в сети.', { name })
    case 'route_pending':
      return t('«{name}» предлагает маршрут к этому адресу, но он не одобрен. Одобрите его в карточке ноды.', { name })
    case 'no_route':
      return t('Ни одна нода не раздает маршрут к этому адресу.')
    case 'same_node':
      return t('Это одна и та же нода, правило ей не нужно.')
    case 'own_network':
      return t('«{name}» сама раздает эту сеть и ходит туда напрямую. Правила на это не действуют.', { name })
    case 'not_in_mesh':
      return t('Адрес публичный, и ни одна нода его не раздает: соединение идет мимо сети, правила на него не действуют.')
    case 'exit_choice':
      return t('Если в клиенте выбран выход через шлюз ({name}), соединение идет через него.', { name })
    case 'exit_opens':
      return t('Адрес раздает «{name}», а это разрешенный источнику шлюз выхода: через него открыты все порты, даже без правила.', { name })
    case 'exit_forced':
      return t('Весь интернет этой ноды идет через шлюз «{name}».', { name })
    case 'exit_closed':
      return t('Интернет этой ноды идет через шлюз «{name}», а он сейчас не раздает выход: не в сети или выход не одобрен.', { name })
    case 'accept_routes':
      return t('Источник должен принимать маршруты. На Linux это включают отдельно: tailscale set --accept-routes.')
    case 'policy_pending':
      return t('В headscale сейчас другая политика. Панель сверяет ее раз в минуту, повторите проверку позже.')
    default:
      return h.code
  }
}

// «Кто куда дойдет»: ответ панели по тем же правилам, что уходят в headscale.
export function AccessCheckModal({
  nodes,
  initialSrc = '',
  initialDst = '',
  onClose,
  onUnauthorized,
}: {
  nodes: Node[]
  initialSrc?: string
  initialDst?: string
  onClose: () => void
  onUnauthorized: () => void
}) {
  const { t, lang } = useI18n()
  const titleId = useId()
  useModalDismiss(onClose)
  const [src, setSrc] = useState(initialSrc)
  const [dst, setDst] = useState(initialDst)
  const [ip, setIp] = useState('')
  const [port, setPort] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<{ port: string; data: AccessCheck } | null>(null)
  // ответ на прежний вопрос не должен лечь под уже измененные поля
  const asked = useRef(0)

  function change(set: (v: string) => void) {
    return (e: { target: { value: string } }) => {
      set(e.target.value)
      asked.current += 1
      setBusy(false)
      setResult(null)
      setError(null)
    }
  }

  const portOk = !port.trim() || (/^\d{1,5}$/.test(port.trim()) && +port >= 1 && +port <= 65535)
  const ready = !!src && !!dst && (dst !== ADDRESS || !!ip.trim()) && portOk && !busy

  async function run(e: FormEvent) {
    e.preventDefault()
    if (!ready) return
    const id = ++asked.current
    setBusy(true)
    setError(null)
    setResult(null)
    try {
      const data = await checkAccess({
        src,
        dst_node: dst === ADDRESS ? '' : dst,
        dst_ip: dst === ADDRESS ? ip.trim() : '',
        port: port.trim() ? Number(port) : null,
      })
      if (id === asked.current) setResult({ port: port.trim(), data })
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) onUnauthorized()
      else if (id === asked.current) setError(err instanceof Error ? err.message : t('Ошибка'))
    } finally {
      if (id === asked.current) setBusy(false)
    }
  }

  const sorted = [...nodes].sort((a, b) => a.name.localeCompare(b.name))
  const data = result?.data
  const open = data ? [...new Set(data.rules.map((r) => portLabel(r.ports, t)))].join(', ') : ''
  const verdict =
    data &&
    (data.verdict === 'ok'
      ? result.port
        ? t('Дойдет до порта {port}', { port: result.port })
        : data.rules.length
          ? t('Дойдет. Открыто: {open}', { open })
          : t('Дойдет')
      : data.verdict === 'direct'
        ? t('Идет мимо сети')
        : t('Не дойдет'))
  const origin = { rule: '', admin: t('админ-устройство'), direction: t('направление') }

  return (
    <div className="modal-backdrop">
      <form className="card modal access-check" role="dialog" aria-modal="true" aria-labelledby={titleId} onSubmit={run}>
        <div className="clients-head">
          <h3 id={titleId}>{t('Проверить доступ')}</h3>
          <button type="button" className="ghost" onClick={onClose}>
            {t('Закрыть')}
          </button>
        </div>
        <label className="field">
          <span>{t('Откуда')}</span>
          <select className="select" value={src} onChange={change(setSrc)}>
            <option value="">{t('Выберите ноду')}</option>
            {sorted.map((n) => (
              <option key={n.id} value={n.id}>
                {n.name}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          <span>{t('Куда')}</span>
          <select className="select" value={dst} onChange={change(setDst)}>
            <option value="">{t('Выберите ноду')}</option>
            <option value={ADDRESS}>{t('IP-адрес (например, за нодой)')}</option>
            {sorted.map((n) => (
              <option key={n.id} value={n.id}>
                {n.name}
              </option>
            ))}
          </select>
        </label>
        {dst === ADDRESS && (
          <label className="field">
            <span>{t('IP-адрес')}</span>
            <input value={ip} onChange={change(setIp)} placeholder="192.168.1.10" />
          </label>
        )}
        <label className="field">
          <span>{t('Порт')}</span>
          <input value={port} inputMode="numeric" onChange={change(setPort)} placeholder={t('любой порт')} />
          {!portOk && <span className="form-error">{t('неверный порт')}</span>}
        </label>
        {error && <p className="form-error" role="alert">{error}</p>}
        {data && (
          <div className={`check-result check-${data.verdict}`} role="status">
            <p className="check-verdict">{verdict}</p>
            {dst === ADDRESS && data.dst_name && (
              <p className="small">{t('Это адрес ноды «{name}».', { name: data.dst_name })}</p>
            )}
            {data.via && <p className="small">{t('Через ноду «{name}»', { name: data.via })}</p>}
            {data.problems.map((h) => (
              <p key={h.code + h.name} className="small">{hintText(h, t, result.port, open)}</p>
            ))}
            {data.notes.map((h) => (
              <p key={h.code + h.name} className="muted small">{hintText(h, t, result.port, open)}</p>
            ))}
            {data.rules.length > 0 && (
              <>
                <p className="muted small">{t('Правила для этой пары:')}</p>
                <ul className="check-rules small">
                  {data.rules.map((r, i) => (
                    <li key={i} className={r.covers ? '' : 'muted'}>
                      {selLabel(r.src, nodes, t)} → {selLabel(r.dst, nodes, t)} : {portLabel(r.ports, t)}
                      {origin[r.origin] && ` (${origin[r.origin]})`}
                      {r.expires_at && `, ${t('до {date}', { date: new Date(r.expires_at).toLocaleString(lang) })}`}
                      {r.note && ` - ${r.note}`}
                    </li>
                  ))}
                </ul>
              </>
            )}
            {data.verdict === 'ok' && !data.notes.some((n) => n.code === 'same_node') && (
              <p className="muted small">
                {t('Проверены правила, связь и маршруты. Если соединения нет, смотрите на самой машине: запущена ли программа на этом порту и пускает ли файрвол.')}
              </p>
            )}
          </div>
        )}
        <div className="modal-actions">
          <button type="submit" disabled={!ready}>{busy ? t('Проверка…') : t('Проверить доступ')}</button>
        </div>
      </form>
    </div>
  )
}
