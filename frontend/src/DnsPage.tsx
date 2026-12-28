import { useCallback, useEffect, useEffectEvent, useRef, useState } from 'react'
import {
  ApiError,
  downloadCa,
  setCa,
  getDnsRecords,
  getHsInfo,
  getToken,
  isNoAnswer,
  listNodes,
  reusedIds,
  setDnsRecords,
  setHsDns,
  type DnsRecords,
  type HsInfo,
  type Node,
} from './api'
import { dnsGrantTarget, dnsTargetIsDevice } from './aclui'
import { GrantModal } from './GrantModal'
import { keepDraft, takeDraft, type DnsDraft } from './dnsdraft'
import { mergeRows, type DnsRow as RecRow } from './dnsrows'
import { useI18n } from './i18n'
import { setUnsaved } from './unsaved'
import { StepUpCancelled, useStepUp } from './StepUpModal'
import { useAclRules } from './useAclRules'
import { useHeadscaleRestart } from './useHeadscaleRestart'

type Props = { onUnauthorized: () => void }

// Грубая проверка «имя в настоящем домене» — только чтобы предупредить заранее.
// Точный список (вся корневая зона IANA) живёт в панели и зашит в сам корень.
const PUBLIC_TLD_HINT =
  /\.(com|net|org|ru|io|dev|app|co|me|info|biz|pro|site|online|xyz|club|shop|cloud|tech|store|su|ua|by|kz|de|fr|uk|us|cn|jp|tv|cc|zip|mov)$/

// строка формы: цель — либо нода (адрес подставляется её текущий), либо адрес
// руками (для того, что стоит ЗА нодой и куда клиента не поставить)
function rowsOf(r: DnsRecords): RecRow[] {
  return r.records.map((x) => ({
    name: x.name,
    node_id: x.node_id,
    ip: x.ip,
    enabled: x.enabled,
    cert: x.cert,
  }))
}

export function DnsPage({ onUnauthorized }: Props) {
  const { t } = useI18n()
  // Сессия кончилась посреди правки: страница закроется, а правка вернется после
  // входа. Все 401 этой страницы идут сюда.
  const draftNow = useRef<DnsDraft>({ names: null, resolvers: null })
  const expired = useCallback(() => {
    keepDraft(getToken(), draftNow.current)
    onUnauthorized()
  }, [onUnauthorized])
  const [restored, setRestored] = useState(false)
  const [recs, setRecs] = useState<DnsRecords | null>(null)
  const [rows, setRows] = useState<RecRow[]>([])
  const [nodes, setNodes] = useState<Node[]>([])
  // список нод не загрузился: выбор ноды в записях недоступен, и это надо
  // сказать, а не показывать первую ноду вместо сохраненной
  const [nodesErr, setNodesErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [caErr, setCaErr] = useState<string | null>(null)
  // перевыпуск корня: открывается по кнопке и требует подтверждения — он
  // обесценивает всё, что подписано, и заставляет обойти устройства заново
  const [rotOpen, setRotOpen] = useState(false)
  const [years, setYears] = useState(20)
  const [caBusy, setCaBusy] = useState(false)
  // Доступ к цели имени прямо из предупреждения: окно «кто может подключаться»
  // к ноде-цели, где уже отмечены все, кто до нее не дойдет.
  const acl = useAclRules(expired)
  // Резолверы, новые имена и корень CA решают, куда ходят и чему верят все ноды:
  // сервер принимает их только после пароля. Снятие имени проходит сразу.
  const stepUp = useStepUp(expired)
  const caTexts = {
    title: t('Центр сертификации (CA)'),
    hint: t('Ноды доверяют корневому сертификату панели. Подтвердите паролем.'),
    action: t('Подтвердить'),
  }
  const [grant, setGrant] = useState<{ target: Node; picked: string[] } | null>(null)

  // резолверы и MagicDNS — вторая половина раздела: настраивается один раз и
  // почти никогда не меняется, поэтому карточка закрыта на «Изменить»
  const [info, setInfo] = useState<HsInfo | null>(null)
  const [magic, setMagic] = useState(false)
  const [override, setOverride] = useState(false)
  const [domain, setDomain] = useState('')
  const [servers, setServers] = useState('')
  const [srvLocked, setSrvLocked] = useState(true)
  const [srvBusy, setSrvBusy] = useState(false)
  const [srvSaved, setSrvSaved] = useState(false)
  const [srvErr, setSrvErr] = useState<string | null>(null)
  const pending = !!(recs?.restart_pending || info?.restart_pending)

  const markApplied = useCallback(() => {
    setInfo((prev) => prev && { ...prev, restart_pending: false })
    setRecs((prev) => prev && { ...prev, restart_pending: false })
  }, [])
  useHeadscaleRestart(pending && !busy && !srvBusy, markApplied, expired)

  // Отказы сервера идут через t(): у известных текстов есть перевод, а
  // отказы с подставленными именем и зоной переводит шаблон (serverErrors.ts).
  const handle = useCallback(
    (err: unknown) => {
      if (err instanceof StepUpCancelled) return
      if (err instanceof ApiError && err.status === 401) expired()
      else setError(err instanceof Error ? t(err.message) : t('Ошибка'))
    },
    [expired, t],
  )
  const handleLoadError = useEffectEvent(handle)
  const handleNodesError = useEffectEvent((err: unknown) => {
    if (err instanceof ApiError && err.status === 401) expired()
    else setNodesErr(err instanceof Error ? err.message : t('Ошибка'))
  })

  const handleInfoError = useEffectEvent((err: unknown) => {
    if (err instanceof ApiError && err.status === 401) expired()
    else setSrvErr(err instanceof Error ? err.message : t('Ошибка'))
  })

  function seed(i: HsInfo) {
    setMagic(i.dns.magic_dns)
    setOverride(i.dns.override_local_dns)
    setDomain(i.dns.base_domain)
    setServers(i.dns.nameservers.join(', '))
  }

  useEffect(() => {
    let active = true
    // В режиме разработки React запускает эффект дважды: забираем правку, когда
    // пришел первый ответ, а не сразу.
    let draft: DnsDraft | null | undefined
    const draftOnce = () => (draft === undefined ? (draft = takeDraft(getToken())) : draft)
    listNodes()
      .then((next) => {
        if (!active) return
        setNodes(next)
        setNodesErr(null)
      })
      .catch((err) => {
        if (active) handleNodesError(err)
      })
    getDnsRecords()
      .then((r) => {
        if (!active) return
        const names = draftOnce()?.names
        setRecs(r)
        setBase(rowsOf(r))
        setRows(names ? mergeRows(names.base, names.rows, rowsOf(r)) : rowsOf(r))
        if (names) setRestored(true)
      })
      .catch((err) => {
        if (active) handleLoadError(err)
      })
    getHsInfo()
      .then((i) => {
        if (!active) return
        setInfo(i)
        seed(i)
        // Настройки успели изменить: правку поверх чужой не накладываем.
        const mine = draftOnce()?.resolvers
        if (!mine || mine.revision !== i.dns.revision) return
        setMagic(mine.magic)
        setOverride(mine.override)
        setDomain(mine.domain)
        setServers(mine.servers)
        setSrvLocked(false)
        setRestored(true)
      })
      .catch((err) => {
        if (active) handleInfoError(err)
      })
    return () => {
      active = false
    }
  }, [])

  // Список, с которого начали правку. Отдельно от recs: те обновляются и посреди
  // правки, и слияние с чужими изменениями приняло бы их за свои.
  const [base, setBase] = useState<RecRow[]>([])
  const dirty = !!recs && JSON.stringify(rows) !== JSON.stringify(base)

  // ответ сервера приходит и тогда, когда правку уже начали
  const dirtyNow = useRef(false)
  useEffect(() => {
    dirtyNow.current = dirty
  }, [dirty])

  function accept(next: DnsRecords, edited?: RecRow[]) {
    const fresh = rowsOf(next)
    setRecs(next)
    setBase(fresh)
    setRows(edited ?? fresh)
  }

  function update(i: number, patch: Partial<RecRow>) {
    setRows(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)))
  }

  // Корень не подписывает имена в настоящих доменах — иначе он мог бы подделать
  // сайт банка для машин, на которых стоит. Имя вида nas.example.com сертификата
  // не получит, и сказать об этом надо здесь, а не в строке ошибки после.
  const caZones = recs?.ca.suffixes ?? []
  const badNames = rows
    .filter((r) => r.cert && r.name.includes('.'))
    .map((r) => r.name.trim().toLowerCase())
    .filter((n) =>
      caZones.length
        ? !caZones.some((z) => n === z || n.endsWith('.' + z))
        : PUBLIC_TLD_HINT.test(n),
    )

  // на что имя ведёт прямо сейчас: адрес берётся у ноды, а не запоминается
  function nodeAddr(id: string): string {
    return nodes.find((n) => n.id === id)?.ip_addresses.join(', ') || ''
  }

  // Состояние сертификата берём с сервера по имени, а не из строки формы: пока
  // правку не сохранили, у новой строки на сервере ещё ничего нет.
  function certLine(name: string): string {
    const rec = recs?.records.find((x) => x.name === name)
    if (!rec || !rec.cert) return ''
    if (rec.cert_status === 'ok')
      return rec.cert_until ? t('сертификат до {date}', { date: rec.cert_until }) : ''
    if (rec.cert_status === 'error')
      return t('сертификат не выдан: {err}', { err: t(rec.cert_error) })
    if (rec.cert_status === 'no_agent')
      return t('сертификат некому забрать: на ноде нет агента. Поставьте его из карточки ноды, «Маршруты».')
    return t('сертификат заказан — нода заберёт его в течение минуты')
  }

  // У имени два ответа: так же назвалась нода, вошедшая в сеть позже записи.
  function clashLine(name: string): string {
    const rec = recs?.records.find((x) => x.name === name)
    return rec?.note && rec.addresses.length ? t(rec.note) : ''
  }

  // Кто получит имя, но не дойдет до цели: headscale раздает имена всем нодам,
  // а доступ дают правила. Такой ноде имя подменит внешний адрес на адрес в меше,
  // и сервис для нее пропадет. Тоже по серверу: несохраненную правку он не видел.
  function reachLine(name: string): string {
    const rec = recs?.records.find((x) => x.name === name)
    if (!rec || !rec.enabled || !rec.unreachable?.length) return ''
    if (dnsTargetIsDevice(rec, nodes))
      return t(
        'Не дойдут до цели: {nodes}. Имя ведет на устройство, а доступ к устройствам правилами не выдается. Переведите цель в серверы.',
        { nodes: rec.unreachable.map((n) => n.name).join(', ') },
      )
    return t(
      'Не дойдут до цели (нет правила доступа): {nodes}. Выдайте им доступ в «Доступах» — иначе имя заменит им внешний адрес на недоступный.',
      { nodes: rec.unreachable.map((n) => n.name).join(', ') },
    )
  }

  function openGrant(name: string) {
    const rec = recs?.records.find((x) => x.name === name)
    const target = rec && dnsGrantTarget(rec, nodes)
    if (!rec || !target) return
    setGrant({ target, picked: rec.unreachable.map((n) => `node:${n.id}`) })
  }

  function canGrant(name: string): boolean {
    const rec = recs?.records.find((x) => x.name === name)
    return !!rec && !!acl.rules && !!dnsGrantTarget(rec, nodes)
  }

  async function applyGrant(next: Parameters<typeof acl.store>[0]) {
    const failed = await acl.store(next)
    // предупреждение считает сервер: после новых правил спрашиваем его заново
    if (failed === null) getDnsRecords().then(showRecs, handle)
    return failed
  }

  // Свежий список с сервера. Незаконченную правку не трогаем: ее при сохранении
  // остановит сверка версии, если список успели изменить.
  function showRecs(next: DnsRecords) {
    if (dirtyNow.current) {
      setRecs((prev) => prev && { ...next, revision: prev.revision })
      return
    }
    accept(next)
  }

  // Сертификат нода забирает в течение минуты, а страница писала «заказан» до
  // перезагрузки, и ошибка выпуска тоже не показывалась.
  const issuing = !!recs?.records.some((r) => r.cert && r.enabled && r.cert_status === 'issuing')
  const refresh = useEffectEvent(() => {
    if (!busy && !srvBusy) getDnsRecords().then(showRecs, () => {})
  })
  useEffect(() => {
    if (!issuing) return
    const id = setInterval(refresh, 15_000)
    return () => clearInterval(id)
  }, [issuing])

  // Ответ потерялся, а корень мог смениться: показываем тот, что на сервере, -
  // отпечаток на этой странице сверяют с поставленным.
  function caFailed(err: unknown) {
    setCaErr(err instanceof Error ? err.message : t('Ошибка'))
    if (!isNoAnswer(err)) return
    getDnsRecords().then((r) => setRecs((prev) => prev && { ...prev, ca: r.ca }), () => {})
  }

  async function save() {
    if (!recs || busy || srvBusy) return
    if (rows.some((r) => !r.name.trim() && (r.ip.trim() || r.node_id))) {
      setSaved(false)
      setError(t('У одной из строк нет имени: впишите его или удалите строку.'))
      return
    }
    if (!window.confirm(t(
      'Сохранить имена? При первой настройке или изменении маршрутов DNS headscale перезапустится. На это время регистрация нод приостановится.',
    ))) return
    setBusy(true)
    setError(null)
    setSaved(false)
    try {
      const records = rows
        .map((r) => ({
          name: r.name.trim(),
          node_id: r.node_id,
          ip: r.ip.trim(),
          enabled: r.enabled,
          cert: r.cert,
        }))
        .filter((r) => r.name)
      const updated = await stepUp.run(
        {
          title: t('Имена внутри сети'),
          hint: t('Имя меняет, куда ноды попадают по этому адресу. Подтвердите паролем.'),
          action: t('Сохранить'),
        },
        () => setDnsRecords(records, recs.revision),
      )
      accept(updated)
      setInfo((prev) => prev && { ...prev, restart_pending: updated.restart_pending })
      setSaved(true)
    } catch (err) {
      handle(err)
      // Без ответа имена могли и сохраниться: тоже берем версию с сервера, иначе
      // повтор вернулся бы отказом «изменили в другом окне».
      if (isNoAnswer(err) || (err instanceof ApiError && err.status === 409 && !reusedIds(err))) {
        try {
          const fresh = await getDnsRecords()
          accept(fresh, mergeRows(base, rows, rowsOf(fresh)))
        } catch (reloadErr) {
          handle(reloadErr)
        }
      }
    } finally {
      setBusy(false)
    }
  }

  const parsedServers = servers
    .split(/[\s,]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  const srvEdited =
    !!info &&
    (magic !== info.dns.magic_dns ||
      override !== info.dns.override_local_dns ||
      domain.trim() !== info.dns.base_domain ||
      parsedServers.join(',') !== info.dns.nameservers.join(','))
  const srvDirty = srvEdited || !!info?.dns.split_repair_required

  const leaving = dirty || (!srvLocked && srvEdited)
  // сохранили или вернули как было: следующая правка уже обычная
  if (restored && !leaving) setRestored(false)
  useEffect(() => {
    draftNow.current = {
      names: dirty ? { base, rows } : null,
      resolvers:
        !srvLocked && srvEdited
          ? { magic, override, domain, servers, revision: info?.dns.revision }
          : null,
    }
  })
  useEffect(() => {
    setUnsaved(leaving)
    return () => setUnsaved(false)
  }, [leaving])

  async function saveServers() {
    if (busy || srvBusy) return
    // Единственная настройка, которой можно отнять у нод их DNS: спрашиваем о ней
    // прямо, а не надеемся, что человек прочитал пояснение под полем.
    if (
      override &&
      parsedServers.length > 0 &&
      info &&
      (!info.dns.override_local_dns || parsedServers.join(',') !== info.dns.nameservers.join(',')) &&
      !window.confirm(
        t(
          'Свои DNS-серверы заберут у ВСЕХ нод весь DNS: сервер со своим резолвером (корпоративный, облачный, локальный) перестанет видеть внутренние имена, а там, где эти серверы из его сети недоступны, потеряет резолв целиком. Имена внутри сети работают и без этого поля. Всё равно задать?',
        ),
      )
    )
      return
    if (
      !window.confirm(
        t(
          'Применить изменения DNS? headscale перезапустится (~10–15 c), на это время регистрация нод приостановится. Смена базового домена меняет MagicDNS-имена всех нод.',
        ),
      )
    )
      return
    setSrvBusy(true)
    setSrvErr(null)
    setSrvSaved(false)
    try {
      const updated = await stepUp.run(
        {
          title: t('Настройки DNS'),
          hint: t('Эти настройки решают, кто отвечает на DNS-запросы нод. Подтвердите паролем.'),
          action: t('Сохранить'),
        },
        () =>
          setHsDns({
            magic_dns: magic,
            override_local_dns: override,
            base_domain: domain.trim(),
            nameservers: parsedServers,
            revision: info?.dns.revision,
          }),
      )
      setInfo(updated)
      setRecs((prev) => prev && { ...prev, restart_pending: updated.restart_pending })
      seed(updated)
      setSrvLocked(true)
      setSrvSaved(true)
    } catch (err) {
      if (err instanceof StepUpCancelled) return
      if (err instanceof ApiError && err.status === 401) expired()
      else setSrvErr(err instanceof Error ? t(err.message) : t('Ошибка'))
      // Настройки изменили в другом окне: показываем их, правку человек повторит.
      if (err instanceof ApiError && err.status === 409) {
        getHsInfo().then((fresh) => {
          if (fresh.dns.revision === info?.dns.revision) return // отказ по другой причине
          setInfo(fresh)
          seed(fresh)
        }, () => {})
      }
    } finally {
      setSrvBusy(false)
    }
  }

  const status = pending ? 'wait' : recs === null ? null : recs.active ? 'active' : 'none'

  return (
    <>
      <div className="page-head">
        <h2>DNS</h2>
      </div>

      {restored && leaving && (
        <p className="muted" role="status">
          {t('Сессия закончилась до сохранения. Правка восстановлена: проверьте ее и сохраните.')}
        </p>
      )}

      <section className="card settings-section">
        <div className="clients-head">
          <h3>{t('Имена внутри сети')}</h3>
          {status && (
            <span className={status === 'active' ? 'pill-ok' : 'pill-muted'} aria-live="polite">
              {status === 'active'
                ? t('настроено')
                : status === 'wait'
                  ? t('записано, ждёт перезапуска headscale')
                  : t('пока не настроено')}
            </span>
          )}
        </div>

        <p className="muted small">
          {t(
            'Имя ведёт на адрес в сети — но только для машин сети. Публичный DNS панель не трогает: снаружи имя ведёт туда же, куда вело, и кто не в сети — заходит как раньше. Так к сервису, закрытому вайтлистом, ходят по внутреннему адресу.',
          )}
        </p>

        {recs === null && rows.length === 0 ? (
          !error && <p className="muted small">{t('загрузка…')}</p>
        ) : rows.length === 0 ? (
          <p className="muted small dns-empty">
            {t(
              'Имён пока нет. Обычный случай: панель или админка живёт на своём имени и закрыта снаружи — добавьте это имя и укажите ноду, на которой она стоит. Второй случай: имя для того, что стоит за нодой и куда клиента не поставить (NAS, IPMI, камера) — тогда вместо ноды укажите адрес вручную.',
            )}
          </p>
        ) : (
          <div className="dns-names">
            <div className="dns-rec-head">
              <span />
              <span>{t('имя')}</span>
              <span />
              <span>{t('на какой ноде')}</span>
              <span>{t('адрес в сети')}</span>
              <span />
              <span />
            </div>
            {rows.map((r, i) => (
              <div className={r.enabled ? 'dns-rec-row' : 'dns-rec-row off'} key={i}>
                {/* Галочка = «вести внутрь сети». Снятая оставляет имя в списке,
                    но нодам его не раздаёт: внутри сети оно снова ведёт наружу. */}
                <input
                  type="checkbox"
                  className="field-checkbox"
                  checked={r.enabled}
                  disabled={busy}
                  title={t('Вести внутрь сети')}
                  aria-label={t('Вести внутрь сети')}
                  onChange={(e) => update(i, { enabled: e.target.checked })}
                />
                <input
                  type="text"
                  className="dns-rec-name mono"
                  value={r.name}
                  disabled={busy}
                  aria-label={t('Имя внутри сети')}
                  placeholder="panel.example.com"
                  onChange={(e) => update(i, { name: e.target.value })}
                />
                <span className="dns-rec-arrow" aria-hidden>
                  →
                </span>
                <select
                  value={r.node_id || 'ip'}
                  disabled={busy}
                  aria-label={t('Куда ведет имя')}
                  onChange={(e) =>
                    update(
                      i,
                      e.target.value === 'ip'
                        ? { node_id: '', ip: '', cert: false }
                        : { node_id: e.target.value, ip: '' },
                    )
                  }
                >
                  {nodes.map((n) => (
                    <option key={n.id} value={n.id}>
                      {n.name}
                    </option>
                  ))}
                  {/* Нода записи удалена или список не загрузился: без этой
                      опции select молча показывал первую ноду из списка. */}
                  {r.node_id && !nodes.some((n) => n.id === r.node_id) && (
                    <option value={r.node_id} disabled>
                      {nodesErr
                        ? t('(нода {id})', { id: r.node_id })
                        : t('(удалена: {id})', { id: r.node_id })}
                    </option>
                  )}
                  <option value="ip">{t('адрес вручную')}</option>
                </select>
                {r.node_id ? (
                  <span className="dns-rec-addr small">
                    {!r.enabled ? (
                      t('ведёт наружу')
                    ) : nodes.find((n) => n.id === r.node_id)?.reused ? (
                      // имя в файл не идет, пока машину на этом id не приняли
                      t('id занят другой машиной - примите ее в карточке ноды')
                    ) : nodeAddr(r.node_id) ? (
                      <code className="chip">{nodeAddr(r.node_id)}</code>
                    ) : (
                      t('нода не найдена')
                    )}
                  </span>
                ) : (
                  <input
                    type="text"
                    className="mono"
                    value={r.ip}
                    disabled={busy}
                    aria-label={t('Адрес цели')}
                    placeholder="192.168.1.10"
                    onChange={(e) => update(i, { ip: e.target.value })}
                  />
                )}
                {/* Сертификат — только у имени, ведущего на ноду: ключ генерится
                    на ней, и положить его больше некуда. */}
                <label
                  className="dns-rec-cert"
                  title={
                    r.node_id
                      ? t('Выпустить сертификат для этого имени')
                      : t('Сертификат возможен только для имени, ведущего на ноду')
                  }
                >
                  <input
                    type="checkbox"
                    className="field-checkbox"
                    disabled={busy || !r.node_id}
                    checked={r.cert}
                    onChange={(e) => update(i, { cert: e.target.checked })}
                  />
                  {t('сертификат')}
                </label>
                <button
                  className="dns-rec-drop"
                  title={t('Убрать')}
                  aria-label={t('Убрать')}
                  disabled={busy}
                  onClick={() => setRows(rows.filter((_, j) => j !== i))}
                >
                  ×
                </button>
                {r.cert && certLine(r.name) && (
                  <span className="dns-rec-certline small">{certLine(r.name)}</span>
                )}
                {clashLine(r.name) && (
                  <span className="dns-rec-reach small">{clashLine(r.name)}</span>
                )}
                {reachLine(r.name) && (
                  <span className="dns-rec-reach small">
                    {reachLine(r.name)}
                    {canGrant(r.name) && (
                      <button
                        className="ghost small dns-rec-grant"
                        disabled={busy || acl.saving}
                        onClick={() => openGrant(r.name)}
                      >
                        {t('Разрешить доступ')}
                      </button>
                    )}
                  </span>
                )}
              </div>
            ))}
          </div>
        )}

        {badNames.length > 0 && (
          <div className="ca-missing">
            <p className="small">
              {caZones.length
                ? t(
                    'Этому CA разрешены только домены {have} — для {want} сертификат выдан не будет. Выпустите его заново: новый подписывает любые внутренние имена, и добавлять домены больше не придётся.',
                    { have: caZones.join(', '), want: badNames.join(', ') },
                  )
                : t(
                    'Похоже, {want} — имя в настоящем интернет-домене. CA такие не подписывает: иначе он мог бы подделать чужой сайт для ваших же машин. Возьмите внутреннее имя, например loki.lab.',
                    { want: badNames.join(', ') },
                  )}
            </p>
          </div>
        )}

        {/* Свой центр сертификации: одна строка про суть, подробности — под
            «Настроить». Раньше здесь висели три абзаца, из которых не было
            видно ни доменов, ни того, где их менять. */}
        {recs?.ca.exists && (
          <div className="dns-ca">
            <div className="clients-head">
              <h4>{t('Центр сертификации (CA)')}</h4>
              <div className="ca-head-actions">
                {[false, true].map((apple) => (
                  <button
                    key={String(apple)}
                    className="ghost small"
                    onClick={() =>
                      downloadCa(apple).then(
                        () => setCaErr(null),
                        (e) => {
                          // сессия сменилась на ходу - не наша ошибка, молчим
                          if (e instanceof DOMException && e.name === 'AbortError') return
                          if (e instanceof ApiError && e.status === 401) expired()
                          else setCaErr(e instanceof Error ? e.message : t('Ошибка'))
                        },
                      )
                    }
                  >
                    {apple ? t('Для iPhone, iPad и Mac') : t('Скачать сертификат')}
                  </button>
                ))}
                <button className="ghost small" onClick={() => setRotOpen(!rotOpen)}>
                  {rotOpen ? t('Свернуть') : t('Настроить')}
                </button>
              </div>
            </div>

            <p className="muted small">
              {t(
                'Подписывает сертификаты для имён внутри сети. Его сертификат должен стоять на устройствах — иначе браузер ругается на каждое имя.',
              )}
            </p>
            <label className="field-check ca-check">
              <input
                type="checkbox"
                className="field-checkbox"
                checked={recs.ca.auto}
                disabled={caBusy}
                onChange={async (e) => {
                  const auto = e.target.checked
                  setCaBusy(true)
                  setCaErr(null)
                  try {
                    const info = await stepUp.run(caTexts, () => setCa({ auto }))
                    setRecs((prev) => prev && { ...prev, ca: info })
                  } catch (err) {
                    if (err instanceof StepUpCancelled) return
                    if (err instanceof ApiError && err.status === 401) expired()
                    else caFailed(err)
                  } finally {
                    setCaBusy(false)
                  }
                }}
              />
              <span>{t('ставить сертификат на ноды автоматически')}</span>
            </label>

            <div className="info-row">
              <span className="muted small">{t('Подписывает')}</span>
              <span className="small">
                {recs.ca.suffixes.length
                  ? t('только {zones} (CA старого образца)', {
                      zones: recs.ca.suffixes.join(', '),
                    })
                  : recs.ca.blocked
                    ? t('любые внутренние имена, кроме {n} публичного домена|любые внутренние имена, кроме {n} публичных доменов|любые внутренние имена, кроме {n} публичных доменов', {
                        n: recs.ca.blocked,
                      })
                    : t('что угодно (ограничений нет)')}
              </span>
            </div>
            <div className="info-row">
              <span className="muted small">{t('Назначение')}</span>
              <span className="small">
                {recs.ca.tls_only
                  ? t('только TLS-серверы')
                  : t('любое: корень выпущен до 0.25.19, подпись кода и почты ему не запрещена')}
              </span>
            </div>
            {recs.ca.stale > 0 && (
              <p className="muted small">
                {t(
                  'Список публичных доменов обновился после выпуска корня: {n} из них корень не запрещает. Панель их не подписывает, но чтобы закрыть их и на устройствах, выпустите корень заново.',
                  { n: recs.ca.stale },
                )}
              </p>
            )}
            <div className="info-row">
              <span className="muted small">{t('Действует до')}</span>
              <span>
                {recs.ca.not_after}
                {Date.parse(recs.ca.not_after) - Date.now() < 60 * 864e5 && (
                  <span className="tag-chip tag-warn">{t('скоро кончится: выпустите корень заново')}</span>
                )}
              </span>
            </div>
            <div className="info-row">
              <span className="muted small">{t('Отпечаток SHA-256')}</span>
              <span className="mono small ca-fp">{recs.ca.fingerprint}</span>
            </div>
            {recs.ca.apple_fingerprint !== recs.ca.fingerprint && (
              <div className="info-row">
                <span className="muted small">{t('Отпечаток для iPhone, iPad и Mac')}</span>
                <span className="mono small ca-fp">{recs.ca.apple_fingerprint}</span>
              </div>
            )}

            {rotOpen && (
              <div className="ca-rotate">
                <div className="ca-rotate-fields">
                  <label className="ca-years">
                    {t('Срок, лет')}
                    <input
                      type="number"
                      min={1}
                      max={30}
                      value={years}
                      onChange={(e) => setYears(Number(e.target.value))}
                      disabled={caBusy}
                    />
                  </label>
                </div>
                <p className="muted small">
                  {t(
                    'Домены придумываете вы: acme, lab, mesh — что угодно, чего нет в интернете. CA подписывает такие имена сам, поэтому новый проект работает сразу и перевыпускать ничего не нужно. Выпускать заново стоит ради другого срока или если корень выпущен до 0.25.19 (см. «Назначение»): прежний сертификат перестанет действовать, ноды подхватят новый за минуту, а на ноутбуках и телефонах его придётся поставить ещё раз.',
                  )}
                </p>
                <div className="dns-actions">
                  <button
                    className="danger small"
                    disabled={caBusy || !Number.isInteger(years) || years < 1 || years > 30}
                    onClick={async () => {
                      if (
                        !window.confirm(
                          t('Выпустить CA заново? Прежний сертификат перестанет действовать.'),
                        )
                      )
                        return
                      setCaBusy(true)
                      setCaErr(null)
                      try {
                        const info = await stepUp.run(caTexts, () =>
                          setCa({ auto: recs.ca.auto, reissue: true, years }),
                        )
                        setRecs((prev) => prev && { ...prev, ca: info })
                        setRotOpen(false)
                      } catch (err) {
                        if (err instanceof StepUpCancelled) return
                        if (err instanceof ApiError && err.status === 401) expired()
                        else caFailed(err)
                      } finally {
                        setCaBusy(false)
                      }
                    }}
                  >
                    {caBusy ? t('Сохранение…') : t('Выпустить заново')}
                  </button>
                </div>
              </div>
            )}

            {(recs.ca.install_sh || recs.ca.install_ps1) && (
              <div className="ca-install">
                <p className="muted small">
                  {t(
                    'Ноды панель обслуживает сама. Машину, которую подключали руками, проще всего научить доверять одной командой — она снимет прежний сертификат панели и поставит текущий:',
                  )}
                </p>
                {recs.ca.install_ps1 && (
                  <>
                    <span className="muted small">
                      {t('Windows (PowerShell от администратора)')}
                    </span>
                    <pre className="enroll-script cmd-oneline">{recs.ca.install_ps1}</pre>
                  </>
                )}
                {recs.ca.install_sh && (
                  <>
                    <span className="muted small">{t('Linux и macOS')}</span>
                    <pre className="enroll-script cmd-oneline">{recs.ca.install_sh}</pre>
                  </>
                )}
                <p className="muted small">
                  {t(
                    'Скрипт печатает отпечаток поставленного сертификата — сверьте с тем, что выше. Android и iOS скриптом не научить: скачайте сертификат кнопкой (для iPhone и iPad он отдельный), перенесите на устройство и включите полное доверие в настройках.',
                  )}
                </p>
              </div>
            )}
            {caErr && <p className="form-error">{caErr}</p>}
          </div>
        )}

        {rows.some((r) => r.cert) && (
          <p className="muted small settings-note">
            {t(
              'Сертификат подписывает панель своим корнем, а ключ генерится на самой ноде и никуда с неё не уезжает. Продление идёт само за месяц до конца; файлы лежат на ноде в /etc/noderoost/certs, и после смены агент запускает /lib65/noderoost-agent/cert-hook.sh, если вы его туда положили.',
            )}
          </p>
        )}

        {error && <p className="form-error">{error}</p>}
        {nodesErr && (
          <p className="form-error">{t('Не удалось загрузить список нод: {error}', { error: nodesErr })}</p>
        )}
        {acl.error && <p className="form-error" role="alert">{acl.error}</p>}
        {saved && !pending && !dirty && <p className="form-ok">{t('Сохранено')}</p>}

        <div className="dns-actions">
          <button
            className="ghost small"
            disabled={busy || !recs}
            onClick={() =>
              // новая строка целится в ноду: имя на адрес ноды — обычный случай,
              // ручной адрес нужен для того, что стоит ЗА нодой
              setRows([
                ...rows,
                {
                  name: '',
                  node_id: nodes[0]?.id ?? '',
                  ip: '',
                  enabled: true,
                  cert: false,
                },
              ])
            }
          >
            {t('Добавить имя')}
          </button>
          <button onClick={save} disabled={busy || srvBusy || !dirty}>
            {busy ? t('Сохранение…') : t('Сохранить')}
          </button>
        </div>

        <p className="muted small settings-note">
          {t(
            'Галочка слева переключает имя между «внутрь сети» и «как снаружи» для всех нод. Имя внутри сети получат и ноды без доступа к указанному серверу. У них адрес перестанет открываться. Первая настройка имен и изменения маршрутов DNS требуют перезапуска headscale.',
          )}
        </p>
      </section>

      {!info && srvErr && (
        <section className="card settings-section">
          <h3>{t('Резолверы и MagicDNS')}</h3>
          <p className="form-error" role="alert">{srvErr}</p>
        </section>
      )}
      {info && (
        <section className="card settings-section">
          <div className="clients-head">
            <h3>{t('Резолверы и MagicDNS')}</h3>
            {srvLocked ? (
              <button className="ghost small" onClick={() => setSrvLocked(false)}>
                {t('Изменить')}
              </button>
            ) : (
              <button
                className="ghost small"
                disabled={srvBusy}
                onClick={() => {
                  seed(info)
                  setSrvLocked(true)
                }}
              >
                {t('Отменить')}
              </button>
            )}
          </div>
          <p className="muted small">
            {t(
              'Короткие имена самих нод (MagicDNS) и то, какими DNS-серверами ноды пользуются. Настраивается один раз при разворачивании сети.',
            )}
          </p>
          <div className="dns-srv-grid">
            <label className="field field-check">
              <input
                type="checkbox"
                className="field-checkbox"
                checked={magic}
                disabled={srvLocked || srvBusy}
                onChange={(e) => setMagic(e.target.checked)}
              />
              <span>MagicDNS</span>
            </label>
            <label className="field">
              <span>{t('Базовый домен')}</span>
              <input
                value={domain}
                disabled={srvLocked || srvBusy}
                onChange={(e) => setDomain(e.target.value)}
                placeholder="noderoost.internal"
              />
            </label>
            <label className="field">
              <span>{t('DNS-серверы (через запятую)')}</span>
              <input
                value={servers}
                disabled={srvLocked || srvBusy}
                onChange={(e) => setServers(e.target.value)}
                placeholder="1.1.1.1, 1.0.0.1"
              />
            </label>
            {override && parsedServers.length > 0 && (
              <p className="form-error">
                {t('При включенном переопределении ноды с DNS из меша используют эти серверы для всех имен.')}
              </p>
            )}
            <label className="field field-check">
              <input
                type="checkbox"
                className="field-checkbox"
                checked={override}
                disabled={srvLocked || srvBusy || parsedServers.length === 0}
                onChange={(e) => setOverride(e.target.checked)}
              />
              <span>{t('Использовать только эти серверы')}</span>
            </label>
          </div>
          <p className="muted small settings-note">
            {t(
              'Эти DNS-серверы отвечают за публичные поддомены под переопределенными именами. Если поле пустое, такие запросы получают NXDOMAIN. Опция «Использовать только эти серверы» также направляет к ним остальные DNS-запросы.',
            )}
          </p>
          {info?.dns.split_repair_required && (
            <p className="muted small settings-note">{t('Примените настройки, чтобы обновить старые маршруты DNS.')}</p>
          )}
          {info?.dns.wide_zones && info.dns.wide_zones.length > 0 && (
            <p className="form-error">
              {t(
                'Слишком широкие зоны DNS: {zones}. Они перехватывают у нод имена за пределами сети. Смените базовый домен, уберите такие имена из списка или удалите зону из dns.nameservers.split в config.yaml.',
                { zones: info.dns.wide_zones.join(', ') },
              )}
            </p>
          )}
          {srvErr && <p className="form-error">{srvErr}</p>}
          {srvSaved && !srvDirty && (
            <p className={pending ? 'muted small' : 'form-ok'} aria-live="polite">
              {pending ? t('записано, ждёт перезапуска headscale') : t('Сохранено')}
            </p>
          )}
          <div className="dns-actions">
            <button onClick={saveServers} disabled={busy || srvBusy || srvLocked || !srvDirty}>
              {srvBusy ? t('Применение…') : t('Применить')}
            </button>
          </div>
          <p className="muted small settings-note">
            {t(
              'Применяется с перезапуском headscale (~10–15 c). Смена базового домена меняет MagicDNS-имена всех нод.',
            )}
          </p>
        </section>
      )}
      {grant && acl.rules && (
        <GrantModal
          node={grant.target}
          role="target"
          nodes={nodes}
          rules={acl.rules}
          initialPicked={grant.picked}
          initialPort="443"
          onUnauthorized={expired}
          onClose={() => setGrant(null)}
          onApply={applyGrant}
        />
      )}
      {acl.stepUpModal}
      {stepUp.modal}
    </>
  )
}
