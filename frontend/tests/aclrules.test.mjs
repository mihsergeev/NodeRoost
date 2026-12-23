import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  expandRules, hasRule, leftText, replacedTerms, sessionsOutlive, setRuleTerm, termExpiry, toggleRule, toLocalInput,
} from '../src/aclrules.ts'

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
