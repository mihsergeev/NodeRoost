import type { AclRule, AclSelector, DnsRecord, Node } from './api'
import { expandRules, parsePorts, selKey } from './aclrules'

type Tr = (s: string, p?: Record<string, string | number>) => string

// Пресеты портов для выбора сервиса.
export const PORT_OPTS: [string, string][] = [
  ['22', 'SSH (22)'],
  ['5432', 'PostgreSQL (5432)'],
  ['80', 'HTTP (80)'],
  ['443', 'HTTPS (443)'],
  ['3389', 'RDP (3389)'],
  ['*', 'любой порт'],
]
const PORT_ORDER = new Map(PORT_OPTS.map(([p], i) => [p, i] as const))

export function parseSel(s: string): AclSelector {
  const i = s.indexOf(':')
  const kind = (s.slice(0, i) || 'any') as AclSelector['kind']
  return { kind, value: s.slice(i + 1) }
}

export function selLabel(sel: AclSelector, nodes: Node[], t: Tr): string {
  if (sel.kind === 'any') return t('Любой')
  if (sel.kind === 'servers') return t('все серверы')
  if (sel.kind === 'internet') return t('🌐 интернет')
  if (sel.kind === 'cidr') return sel.value
  if (sel.kind === 'tag') return `#${sel.value}`
  // ноду могли удалить мимо панели (headscale CLI, истёкший ключ): правило
  // ещё лежит, но не действует — так и пишем, а не голым «#5»
  // (списка нод еще нет - не знаем, удалена ли она)
  if (nodes.length === 0) return t('нода №{id}', { id: sel.value })
  return nodes.find((n) => n.id === sel.value)?.name ?? t('удалённая нода')
}

// Список ролей (тегов) во всей сети — из forced_tags нод, без префикса «tag:».
export function roleList(nodes: Node[]): string[] {
  const set = new Set<string>()
  for (const n of nodes) for (const tg of n.forced_tags) set.add(tg.replace(/^tag:/, ''))
  return [...set].sort()
}

export function portLabel(port: string, t: Tr): string {
  if (port === '*') return t('всё')
  const p = PORT_OPTS.find(([v]) => v === port)
  // показываем номер: пресет → «SSH (22)», свой порт → как есть (напр. «2221»)
  return p ? p[1] : port
}

// Известные порты — подсказка «что это за порт» при вводе своего.
const WELL_KNOWN: Record<string, string> = {
  '21': 'FTP', '22': 'SSH', '23': 'Telnet', '25': 'SMTP', '53': 'DNS',
  '80': 'HTTP', '110': 'POP3', '123': 'NTP', '143': 'IMAP', '161': 'SNMP',
  '389': 'LDAP', '443': 'HTTPS', '445': 'SMB', '465': 'SMTPS', '587': 'SMTP',
  '636': 'LDAPS', '993': 'IMAPS', '995': 'POP3S', '1194': 'OpenVPN',
  '1433': 'MS SQL', '1521': 'Oracle', '2049': 'NFS', '3306': 'MySQL/MariaDB',
  '3389': 'RDP', '5432': 'PostgreSQL', '5672': 'RabbitMQ', '5900': 'VNC',
  '6379': 'Redis', '8080': 'HTTP (alt)', '8443': 'HTTPS (alt)', '9090': 'Prometheus',
  '9200': 'Elasticsearch', '11211': 'Memcached', '27017': 'MongoDB', '51820': 'WireGuard',
}

// Подсказка под полем своего порта: что это за порт (или что он нестандартный).
// К списку и диапазону пояснять нечего.
export function portHint(port: string, t: Tr): string {
  if (!port.trim()) return ''
  const p = parsePorts(port)
  if (p === null) return t('неверный порт')
  if (!/^\d+$/.test(p)) return ''
  return WELL_KNOWN[p]
    ? t('порт {p} — обычно {name}', { p, name: WELL_KNOWN[p] })
    : t('порт {p} — нестандартный', { p })
}

// Группировка выдач: lens 'who' — по источнику (кому дали), 'server' — по назначению (кто ходит сюда).
// other - вторая сторона выдачи вместе с самим правилом (срок, заметка).
export type GrantOther = { sel: AclSelector; rule: AclRule }
export type GrantRow = { port: string; others: GrantOther[] }
export type Grant = { entity: AclSelector; rows: GrantRow[] }

const KIND_ORDER: Record<AclSelector['kind'], number> = {
  tag: 1,
  servers: 2,
  node: 3,
  internet: 4,
  cidr: 5,
  any: 6,
}

export function groupGrants(rules: AclRule[], lens: 'who' | 'server'): Grant[] {
  const map = new Map<
    string,
    { entity: AclSelector; ports: Map<string, Map<string, GrantOther>> }
  >()
  for (const r of expandRules(rules)) {
    const entity = lens === 'who' ? r.src : r.dst
    const other = lens === 'who' ? r.dst : r.src
    const ek = selKey(entity)
    let g = map.get(ek)
    if (!g) {
      g = { entity, ports: new Map() }
      map.set(ek, g)
    }
    let pm = g.ports.get(r.ports)
    if (!pm) {
      pm = new Map()
      g.ports.set(r.ports, pm)
    }
    pm.set(selKey(other), { sel: other, rule: r })
  }
  const grants = [...map.values()].map((g) => ({
    entity: g.entity,
    rows: [...g.ports.entries()]
      .map(([port, others]) => ({ port, others: [...others.values()] }))
      .sort((a, b) => (PORT_ORDER.get(a.port) ?? 99) - (PORT_ORDER.get(b.port) ?? 99)),
  }))
  return grants.sort((a, b) => {
    const k = KIND_ORDER[a.entity.kind] - KIND_ORDER[b.entity.kind]
    return k !== 0 ? k : selKey(a.entity).localeCompare(selKey(b.entity))
  })
}

// Нода, к которой из предупреждения DNS можно выдать доступ: цель имени — либо
// выбранная нода, либо ручной адрес, совпавший с адресом ноды (так же считает
// панель). Только обычный сервер: к устройству и админ-устройству подключаться
// нельзя, правило на них движок всё равно отбросит, и кнопка бы обманывала.
export function dnsTargetNode(rec: DnsRecord, nodes: Node[]): Node | undefined {
  return rec.node_id
    ? nodes.find((n) => n.id === rec.node_id)
    : rec.ip
      ? nodes.find((n) => n.ip_addresses.includes(rec.ip))
      : undefined
}

export function dnsGrantTarget(rec: DnsRecord, nodes: Node[]): Node | undefined {
  const target = dnsTargetNode(rec, nodes)
  return target && target.kind === 'server' && !target.admin ? target : undefined
}

// Имя ведет на устройство: устройство не бывает назначением правила (это
// инвариант политики, см. backend/app/aclgen.py), и совет «выдайте доступ»
// здесь не поможет.
export function dnsTargetIsDevice(rec: DnsRecord, nodes: Node[]): boolean {
  const target = dnsTargetNode(rec, nodes)
  return !!target && target.kind !== 'server'
}
