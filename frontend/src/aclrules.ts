// Правка набора правил доступа и их сроков. Без React и JSX: этот файл грузят
// node-тесты (tests/aclrules.test.mjs).
import type { AclRule, AclSelector, Direction, Node } from './api'

type Tr = (s: string, p?: Record<string, string | number>) => string

// Срок и заметка выдачи. expires_at: ISO 8601, пусто - бессрочно.
export type RuleTerm = { expires_at: string; note: string }

export function selKey(sel: AclSelector): string {
  return `${sel.kind}:${sel.value}`
}

function pairKey(src: AclSelector, dst: AclSelector, port: string): string {
  return `${selKey(src)}>${selKey(dst)}|${port}`
}

// До какого момента действует правило, мс; бессрочное - бесконечность.
export function expiresMs(rule: { expires_at?: string }): number {
  return rule.expires_at ? Date.parse(rule.expires_at) : Infinity
}

export function splitPorts(ports: string): string[] {
  return ports.split(',').map((s) => s.trim()).filter(Boolean)
}

// Порты из поля ввода в том виде, в каком их примет сервер (validate_ports):
// «*», номера и диапазоны через запятую. null - так нельзя.
export function parsePorts(input: string): string | null {
  const v = input.trim().replace(/\s*([,-])\s*/g, '$1')
  if (v === '*') return v
  if (!/^\d{1,5}(-\d{1,5})?(,\d{1,5}(-\d{1,5})?)*$/.test(v)) return null
  const ok = v.split(',').every((part) => {
    const [from, to = from] = part.split('-').map(Number)
    return from >= 1 && to <= 65535 && from <= to
  })
  return ok ? v : null
}

// Разворачиваем правила в «одно правило = один порт» (сплит по запятой). Из двух
// правил на одно и то же остается более долгое: именно оно и действует в сети.
export function expandRules(rules: AclRule[]): AclRule[] {
  const out = new Map<string, AclRule>()
  for (const r of rules) {
    for (const p of splitPorts(String(r.ports))) {
      const k = pairKey(r.src, r.dst, p)
      const seen = out.get(k)
      if (!seen || expiresMs(r) > expiresMs(seen)) out.set(k, { ...r, ports: p })
    }
  }
  return [...out.values()]
}

// Обратно: одинаковые доступы одним правилом со списком портов. Предел сервера
// (500) считает правила, и после разбивки по портам в него не помещался набор,
// который до нее помещался: нельзя было даже снять доступ.
export function packRules(rules: AclRule[]): AclRule[] {
  const out: AclRule[] = []
  const open = new Map<string, AclRule>()
  for (const r of expandRules(rules)) {
    const k = JSON.stringify([selKey(r.src), selKey(r.dst), r.expires_at ?? '', r.note ?? '', r.created_at ?? ''])
    const prev = open.get(k)
    // 200 - предел длины списка портов на сервере
    if (prev && r.ports !== '*' && prev.ports !== '*' && prev.ports.length + r.ports.length < 200) {
      prev.ports += `,${r.ports}`
    } else {
      const next = { ...r }
      out.push(next)
      open.set(k, next)
    }
  }
  return out
}

// Включить/выключить связь src→dst:port, вернуть новый (развёрнутый) набор.
// port бывает списком («22,80»): каждый порт - отдельный доступ со своим сроком.
// Повторная выдача заменяет срок, а прежнюю заметку без новой не стирает.
export function toggleRule(
  rules: AclRule[],
  src: AclSelector,
  dst: AclSelector,
  port: string,
  on: boolean,
  term: RuleTerm = { expires_at: '', note: '' },
): AclRule[] {
  let next = expandRules(rules)
  for (const p of splitPorts(port)) {
    const key = pairKey(src, dst, p)
    const prev = next.find((r) => pairKey(r.src, r.dst, r.ports) === key)
    next = next.filter((r) => r !== prev)
    if (on) {
      next.push({
        src,
        dst,
        ports: p,
        expires_at: term.expires_at,
        note: term.note || prev?.note || '',
        ...(prev?.created_at ? { created_at: prev.created_at } : {}),
      })
    }
  }
  return next
}

// Поменять срок и заметку уже выданного доступа, не трогая остальное. Если срок
// вышел, пока окно было открыто, доступа в наборе уже нет - выдаем его заново.
export function setRuleTerm(rules: AclRule[], rule: AclRule, term: RuleTerm): AclRule[] {
  const key = pairKey(rule.src, rule.dst, rule.ports)
  const all = expandRules(rules)
  const found = all.some((r) => pairKey(r.src, r.dst, r.ports) === key)
  if (!found) return [...all, { src: rule.src, dst: rule.dst, ports: rule.ports, ...term }]
  return all.map((r) => (pairKey(r.src, r.dst, r.ports) === key ? { ...r, ...term } : r))
}

// Есть ли еще доступ в списке: срок мог выйти, пока окно с ним было открыто.
export function hasRule(rules: AclRule[], rule: AclRule): boolean {
  const known = new Set(expandRules(rules).map((r) => pairKey(r.src, r.dst, r.ports)))
  return expandRules([rule]).some((r) => known.has(pairKey(r.src, r.dst, r.ports)))
}

// Где снятый доступ не оборвет уже открытое соединение: серверы без агента,
// который это умеет, и адреса за нодой (соединение идет через нее насквозь).
export function sessionsOutlive(
  dsts: AclSelector[],
  nodes: Node[],
): { servers: string[]; cut: boolean; behind: boolean } {
  const targets = nodes.filter(
    (n) =>
      n.kind === 'server' &&
      dsts.some(
        (d) =>
          d.kind === 'servers' ||
          d.kind === 'any' ||
          (d.kind === 'node' && d.value === n.id) ||
          (d.kind === 'tag' &&
            n.tags.some((g) => g.replace(/^tag:/, '') === d.value.replace(/^tag:/, '').toLowerCase())) ||
          (d.kind === 'cidr' && n.ip_addresses.includes(d.value)),
      ),
  )
  const mesh = new Set(nodes.flatMap((n) => n.ip_addresses))
  return {
    servers: targets.filter((n) => !n.cuts_sessions).map((n) => n.name),
    cut: targets.some((n) => n.cuts_sessions),
    behind: dsts.some((d) => d.kind === 'cidr' && !mesh.has(d.value)),
  }
}

// У скольких пар доступ на этот порт уже выдан с другим сроком: выдача его
// заменит, в том числе бессрочный - временным. Об этом окно предупреждает.
export function replacedTerms(
  rules: AclRule[],
  pairs: [AclSelector, AclSelector][],
  port: string,
  expiresAt: string,
): number {
  const known = new Map(
    expandRules(rules).map((r) => [pairKey(r.src, r.dst, r.ports), r.expires_at ?? '']),
  )
  const ports = splitPorts(port)
  return pairs.filter(([src, dst]) =>
    ports.some((p) => {
      const was = known.get(pairKey(src, dst, p))
      return was !== undefined && was !== expiresAt
    }),
  ).length
}

export const TERM_OPTS: [string, string][] = [
  ['', 'Без срока'],
  ['1', '1 час'],
  ['24', '1 день'],
  ['72', '3 дня'],
  ['168', '7 дней'],
  ['720', '30 дней'],
  ['custom', 'До даты…'],
]

// Выбор в форме → ISO. null - дата не введена или уже прошла. now - время сервера
// (serverNow): срок он отсчитывает по своим часам, а не по часам этого устройства.
export function termExpiry(choice: string, custom: string, now = Date.now()): string | null {
  if (!choice) return ''
  const at = choice === 'custom' ? new Date(custom).getTime() : now + Number(choice) * 3_600_000
  return Number.isFinite(at) && at > now ? new Date(at).toISOString() : null
}

// ISO → значение поля datetime-local (в часовом поясе браузера).
export function toLocalInput(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  const two = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())}T${two(d.getHours())}:${two(d.getMinutes())}`
}

// Сколько осталось доступу: «еще 3 дн.», «еще 5 ч», «еще 12 мин».
export function leftText(expiresAt: string, t: Tr, now = Date.now()): string {
  const minutes = Math.ceil((Date.parse(expiresAt) - now) / 60_000)
  if (!(minutes > 0)) return t('срок вышел')
  if (minutes < 60) return t('еще {n} мин', { n: minutes })
  if (minutes < 48 * 60) return t('еще {n} ч', { n: Math.floor(minutes / 60) })
  return t('еще {n} дн.', { n: Math.floor(minutes / 1440) })
}

const roleOf = (tag: string) => tag.trim().toLowerCase().replace(/^tag:/, '')

// Правила, которые касаются ноды не по имени: через роль, «все серверы» или
// «Любой». Без них карточка писала «всё запрещено» при открытом доступе. side:
// target - кто ходит сюда, source - куда ходит нода. Что считать целью - как в
// политике (backend/app/aclgen.py): устройство целью не бывает, а роль, которая
// висит и на устройстве, из целей выпадает целиком.
export function sharedRules(rules: AclRule[], node: Node, nodes: Node[], side: 'target' | 'source'): AclRule[] {
  const server = node.kind === 'server'
  if (side === 'target' && !server) return []
  const roles = new Set(node.tags.map(roleOf))
  const onDevice = new Set(nodes.filter((n) => n.kind !== 'server').flatMap((n) => n.tags.map(roleOf)))
  return expandRules(rules).filter((r) => {
    const own = side === 'target' ? r.dst : r.src
    const other = side === 'target' ? r.src : r.dst
    if (other.kind === 'node' && other.value === node.id) return false
    if (own.kind === 'any') return true
    if (own.kind === 'servers') return server
    if (own.kind === 'tag') {
      const role = roleOf(own.value)
      return roles.has(role) && (side === 'source' || !onDevice.has(role))
    }
    if (own.kind === 'cidr') return node.ip_addresses.includes(own.value.replace(/\/32$/, ''))
    return false
  })
}

// Направления из «Маршрутизации», по которым нода ходит на внешние адреса: доступ
// дают и они, а карточка писала «никуда». Кто источник - как в backend/app/routing.py.
export function nodeDirections(directions: Direction[], node: Node): Direction[] {
  return directions.filter((d) => {
    if (!d.ips.length || d.via === node.id) return false
    if (d.src_kind === 'devices') return node.kind !== 'server'
    if (d.src_kind === 'servers') return node.kind === 'server'
    return d.src.includes(node.id)
  })
}
