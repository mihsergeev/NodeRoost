// Канонический вид маршрута для сравнения: у IPv4 обнуляем биты хоста
// (10.0.0.1/24 → 10.0.0.0/24), у IPv6 приводим адрес к нижнему регистру, без
// длины префикса - адрес хоста (/32 и /128). Иначе одна и та же подсеть,
// записанная по-разному, попадала в список дважды.
export function canonCidr(raw: string): string {
  const v = raw.trim()
  if (v.includes(':')) {
    const [addr, len] = v.split('/', 2)
    return `${addr.toLowerCase()}/${len ?? '128'}`
  }
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?:\/(\d{1,2}))?$/.exec(v)
  if (!m) return v
  const oct = m.slice(1, 5).map(Number)
  const len = m[5] === undefined ? 32 : Number(m[5])
  // не адрес - отдаем как есть, разбираться будет бэкенд
  if (oct.some((o) => o > 255) || len > 32) return v
  const ip = ((oct[0] << 24) | (oct[1] << 16) | (oct[2] << 8) | oct[3]) >>> 0
  // сдвиг на 32 в JS - это сдвиг на 0, поэтому /0 отдельно
  const mask = len === 0 ? 0 : (0xffffffff << (32 - len)) >>> 0
  const net = (ip & mask) >>> 0
  return `${net >>> 24}.${(net >>> 16) & 255}.${(net >>> 8) & 255}.${net & 255}/${len}`
}

// Пересекаются ли две подсети IPv4: вложенные друг в друга «10.0.0.0/8» и «10.5.0.0/16».
export function cidrsOverlap(a: string, b: string): boolean {
  const [x, y] = [canonCidr(a), canonCidr(b)].map((v) => v.split('/'))
  if (x.length < 2 || y.length < 2) return false
  const wide = Math.min(Number(x[1]), Number(y[1]))
  return canonCidr(`${x[0]}/${wide}`) === canonCidr(`${y[0]}/${wide}`)
}
