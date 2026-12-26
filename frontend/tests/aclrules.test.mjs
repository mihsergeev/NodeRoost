import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  expandRules,
  packRules, hasRule, leftText, nodeDirections, parsePorts, replacedTerms, sessionsOutlive, setRuleTerm, sharedRules, termExpiry, toggleRule, toLocalInput,
} from '../src/aclrules.ts'
import { serverEn } from '../src/serverErrors.ts'

const node = (value) => ({ kind: 'node', value })
const rule = (ports, extra = {}) => ({ src: node('1'), dst: node('2'), ports, ...extra })
const SOON = '2030-01-01T00:00:00+00:00'
const LATER = '2031-01-01T00:00:00+00:00'

test('splitting ports keeps the term and the note', () => {
  assert.deepEqual(expandRules([rule('22,443', { expires_at: SOON, note: 'n' })]), [
    rule('22', { expires_at: SOON, note: 'n' }),
    rule('443', { expires_at: SOON, note: 'n' }),
  ])
})

test('ports of the same access travel as one rule', () => {
  const node = (value) => ({ kind: 'node', value })
  const rules = Array.from({ length: 170 }, (_, i) => ({ src: node('1'), dst: node(String(i + 2)), ports: '22,80,443' }))
  const next = toggleRule(rules, node('1'), node('2'), '80', false)
  assert.equal(next.length, 509)
  const packed = packRules(next)
  assert.equal(packed.length, 170)
  assert.deepEqual(expandRules(packed), next)
  // другой срок, заметка или дата выдачи - отдельное правило, «*» не склеиваем
  const own = [
    { src: node('1'), dst: node('2'), ports: '22' },
    { src: node('1'), dst: node('2'), ports: '80', expires_at: '2030-01-01T00:00:00+00:00' },
    { src: node('1'), dst: node('2'), ports: '443', note: 'n' },
    { src: node('1'), dst: node('2'), ports: '*' },
  ]
  assert.deepEqual(packRules(own), own)
  const many = Array.from({ length: 100 }, (_, i) => ({ src: node('1'), dst: node('2'), ports: String(10000 + i) }))
  assert.ok(packRules(many).every((r) => r.ports.length <= 200))
})

test('of two rules for the same access the longer one is shown', () => {
  assert.equal(expandRules([rule('22', { expires_at: SOON }), rule('22', { expires_at: LATER })])[0].expires_at, LATER)
  assert.equal(expandRules([rule('22'), rule('22', { expires_at: LATER })])[0].expires_at, undefined)
})

test('removing one access leaves the terms of the others', () => {
  const rules = [rule('22,443', { expires_at: SOON, note: 'n' })]
  assert.deepEqual(toggleRule(rules, node('1'), node('2'), '22', false), [
    rule('443', { expires_at: SOON, note: 'n' }),
  ])
})

test('granting again replaces the term and keeps the old note', () => {
  const rules = [rule('22', { note: 'n', created_at: SOON })]
  assert.deepEqual(toggleRule(rules, node('1'), node('2'), '22', true, { expires_at: LATER, note: '' }), [
    rule('22', { expires_at: LATER, note: 'n', created_at: SOON }),
  ])
  const pairs = [[node('1'), node('2')], [node('1'), node('3')]]
  assert.equal(replacedTerms(rules, pairs, '22', LATER), 1)
  assert.equal(replacedTerms(rules, pairs, '22', ''), 0)
})

test('editing the term touches one access and can clear the note', () => {
  const rules = [rule('22,443', { note: 'n' })]
  assert.deepEqual(setRuleTerm(rules, rule('443'), { expires_at: SOON, note: '' }), [
    rule('22', { note: 'n' }),
    rule('443', { expires_at: SOON, note: '' }),
  ])
})

test('editing an access that has just expired grants it again', () => {
  const gone = rule('22', { expires_at: SOON, created_at: SOON })
  assert.deepEqual(setRuleTerm([rule('443')], gone, { expires_at: LATER, note: '' }), [
    rule('443'),
    rule('22', { expires_at: LATER, note: '' }),
  ])
})

test('servers whose agent does not cut open connections are named', () => {
  const srv = (id, extra = {}) => ({
    id, name: `srv${id}`, kind: 'server', tags: [], ip_addresses: [`100.64.0.${id}`], ...extra,
  })
  const nodes = [
    srv('1', { cuts_sessions: true, tags: ['tag:web'] }), srv('2', { tags: ['tag:web'] }), srv('3'),
    srv('4', { kind: 'device', tags: ['tag:web'] }),
  ]
  const names = (...dsts) => sessionsOutlive(dsts, nodes).servers
  assert.deepEqual(names(node('1')), [])
  assert.equal(sessionsOutlive([node('1')], nodes).cut, true)
  assert.deepEqual(names(node('1'), node('2')), ['srv2'])
  assert.deepEqual(names({ kind: 'tag', value: 'Web' }), ['srv2'])
  assert.deepEqual(names({ kind: 'servers', value: '' }), ['srv2', 'srv3'])
  assert.deepEqual(sessionsOutlive([{ kind: 'cidr', value: '100.64.0.3' }], nodes), {
    servers: ['srv3'], cut: false, behind: false,
  })
  assert.deepEqual(sessionsOutlive([{ kind: 'cidr', value: '10.0.0.0/8' }], nodes), {
    servers: [], cut: false, behind: true,
  })
})

test('the chosen term becomes a date in the future or nothing', () => {
  const now = Date.parse('2030-01-01T00:00:00Z')
  assert.equal(termExpiry('', '', now), '')
  assert.equal(termExpiry('72', '', now), '2030-01-04T00:00:00.000Z')
  assert.equal(termExpiry('custom', '', now), null)
  assert.equal(termExpiry('custom', '2029-12-01T10:00', now), null)
  const local = toLocalInput('2030-02-01T10:30:00Z')
  assert.equal(termExpiry('custom', local, now), '2030-02-01T10:30:00.000Z')
})

test('the time left is rounded so that it never promises more', () => {
  const t = (s, p) => s.replace('{n}', p?.n)
  const now = Date.parse('2030-01-01T00:00:00Z')
  const left = (iso) => leftText(iso, t, now)
  assert.equal(left('2029-12-31T23:59:00Z'), 'срок вышел')
  assert.equal(left('2030-01-01T00:00:30Z'), 'еще 1 мин')
  assert.equal(left('2030-01-01T05:59:00Z'), 'еще 5 ч')
  assert.equal(left('2030-01-04T00:00:00Z'), 'еще 3 дн.')
})

test('a window with an access that has ended notices that it is gone', () => {
  const rules = [rule('22,443')]
  assert.equal(hasRule(rules, rule('443')), true)
  assert.equal(hasRule(rules, rule('22,443')), true)
  assert.equal(hasRule(rules, rule('80')), false)
  assert.equal(hasRule([], rule('22')), false)
})

test('a list of ports is granted, replaced and removed port by port', () => {
  const rules = [rule('22', { expires_at: SOON }), rule('443', { note: 'n' })]
  const both = toggleRule(rules, node('1'), node('2'), '22,80', true, { expires_at: LATER, note: '' })
  assert.deepEqual(both.map((r) => [r.ports, r.expires_at]), [['443', undefined], ['22', LATER], ['80', LATER]])
  assert.deepEqual(toggleRule(both, node('1'), node('2'), '22,80', false), [rule('443', { note: 'n' })])

  const pairs = [[node('1'), node('2')], [node('1'), node('3')]]
  assert.equal(replacedTerms(rules, pairs, '22,80', LATER), 1)
  assert.equal(replacedTerms(rules, pairs, '80,8080', LATER), 0)
})

test('custom ports are accepted exactly as the server accepts them', () => {
  assert.equal(parsePorts(' 22, 80 '), '22,80')
  assert.equal(parsePorts('8000 - 8080'), '8000-8080')
  assert.equal(parsePorts('*'), '*')
  for (const bad of ['', '0', '70000', '80,', '9000-8000', '22 80', 'ssh', '1-2-3', '*,22']) {
    assert.equal(parsePorts(bad), null, bad)
  }
})

test('terms are counted from the server time when the local clock is off', () => {
  const server = Date.parse('2030-01-01T12:00:00Z')
  assert.equal(termExpiry('1', '', server), '2030-01-01T13:00:00.000Z')
  // дата из формы - момент: поправка сдвигает только границу «уже прошло»
  const date = toLocalInput('2030-01-01T12:01:00Z')
  assert.equal(termExpiry('custom', date, server), '2030-01-01T12:01:00.000Z')
  assert.equal(termExpiry('custom', date, server + 120_000), null)
})

test('the node card sees access given through a role, all servers or anyone', () => {
  const server = { id: '2', kind: 'server', tags: ['tag:web'], ip_addresses: ['100.64.0.2'] }
  const device = { id: '1', kind: 'device', tags: [], ip_addresses: ['100.64.0.1'] }
  const nodes = [server, device]
  const any = { kind: 'any', value: '' }
  const servers = { kind: 'servers', value: '' }
  const web = { kind: 'tag', value: 'Web' }
  const rules = [
    { src: any, dst: web, ports: '80,443' },
    { src: node('1'), dst: servers, ports: '22' },
    rule('5432'),
    { src: node('1'), dst: { kind: 'tag', value: 'db' }, ports: '1' },
  ]
  // правило на саму ноду показывается отдельно, чужая роль ее не касается
  assert.deepEqual(sharedRules(rules, server, nodes, 'target').map((r) => r.ports), ['80', '443', '22'])
  assert.deepEqual(sharedRules(rules, device, nodes, 'source').map((r) => r.ports), ['80', '443'])
  // устройство целью не бывает, и роль, которая висит и на нем, тоже
  assert.deepEqual(sharedRules([{ src: node('9'), dst: any, ports: '*' }], device, nodes, 'target'), [])
  const tagged = { ...device, tags: ['tag:web'] }
  assert.deepEqual(sharedRules(rules, server, [server, tagged], 'target').map((r) => r.ports), ['22'])
})

test('directions of a node: by name, for all devices, for all servers', () => {
  const dir = (id, extra) => ({ id, src: [], via: '9', ips: ['203.0.113.7/32'], ports: '443', ...extra })
  const all = [
    dir('a', { src_kind: 'node', src: ['1'] }), dir('b', { src_kind: 'devices' }), dir('c', { src_kind: 'servers' }),
    dir('d', { src_kind: 'node', src: ['1'], ips: [] }),
  ]
  const ids = (id, kind) => nodeDirections(all, { id, kind }).map((d) => d.id)
  assert.deepEqual(ids('1', 'device'), ['a', 'b'])
  assert.deepEqual(ids('2', 'server'), ['c'])
  assert.deepEqual(ids('9', 'server'), [])
})

test('reasons inside a failed check are translated', () => {
  assert.equal(serverEn('Webhook: UrlNotAllowed: Имя не резолвится'), 'Webhook: UrlNotAllowed: The name does not resolve')
  assert.equal(
    serverEn('Бэкап не сохранён, self-тест не пройден: нет headscale/db.sqlite; нет panel.json'),
    'The backup was not saved, the self-test failed: no headscale/db.sqlite; no panel.json',
  )
})
