// Правка раздела DNS, которую не успели сохранить до конца сессии. Страница на
// 401 закрывается, и введенное приходилось набирать заново. Держим только в
// памяти вкладки и только для того, кто правил: войти может другой человек.
// Без React: файл грузят node-тесты (tests/dnsdraft.test.mjs).
import type { DnsRow } from './dnsrows'

export type DnsDraft = {
  names: { base: DnsRow[]; rows: DnsRow[] } | null
  resolvers: {
    magic: boolean
    override: boolean
    domain: string
    servers: string
    revision: string | undefined
  } | null
}

let kept: { user: string; draft: DnsDraft } | null = null

// Подпись не проверяем: имя нужно, чтобы сравнить два входа, прав оно не дает.
function userOf(token: string | null): string | null {
  try {
    const body = (token ?? '').split('.')[1].replace(/-/g, '+').replace(/_/g, '/')
    const sub: unknown = JSON.parse(atob(body)).sub
    return typeof sub === 'string' && sub ? sub : null
  } catch {
    return null
  }
}

export function keepDraft(token: string | null, draft: DnsDraft) {
  const user = userOf(token)
  if (user && (draft.names || draft.resolvers)) kept = { user, draft }
}

// Отдает правку один раз. Вошел другой - стирает.
export function takeDraft(token: string | null): DnsDraft | null {
  const found = kept
  kept = null
  return found && found.user === userOf(token) ? found.draft : null
}

export function clearDraft() {
  kept = null
}
