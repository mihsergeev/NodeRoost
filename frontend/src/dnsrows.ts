// Слияние правки имен с тем, что за это время сохранили в другом окне. Без React:
// файл грузят node-тесты (tests/dnsrows.test.mjs).
export type DnsRow = {
  name: string
  node_id: string
  ip: string
  enabled: boolean
  cert: boolean
}

// base - список, с которого начинали правку, mine - форма, theirs - список с сервера.
// Чего человек не трогал, берем с сервера; его правки остаются.
export function mergeRows(base: DnsRow[], mine: DnsRow[], theirs: DnsRow[]): DnsRow[] {
  const key = (r: DnsRow) => r.name.trim().toLowerCase()
  const same = (a?: DnsRow, b?: DnsRow) =>
    !!a && !!b && a.node_id === b.node_id && a.ip.trim() === b.ip.trim() && a.enabled === b.enabled && a.cert === b.cert
  const was = new Map(base.map((r) => [key(r), r]))
  const now = new Map(theirs.map((r) => [key(r), r]))
  const kept = mine.flatMap((r) => {
    const k = key(r)
    if (!same(r, was.get(k))) return [r]
    const fresh = now.get(k) // не менял: как на сервере, а снятое там убираем
    return fresh ? [fresh] : []
  })
  const seen = new Set(mine.map(key))
  return [...kept, ...theirs.filter((r) => !seen.has(key(r)) && !was.has(key(r)))]
}
