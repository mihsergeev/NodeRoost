import assert from 'node:assert/strict'
import { test } from 'node:test'
import { clearDraft, keepDraft, takeDraft } from '../src/dnsdraft.ts'

const token = (sub, iat) => `h.${Buffer.from(JSON.stringify({ sub, iat })).toString('base64url')}.s`
const draft = { names: { base: [], rows: [{ name: 'nas', node_id: '', ip: '10.0.0.1', enabled: true, cert: false }] }, resolvers: null }

test('an unsaved DNS edit returns once, and only to the same user', () => {
  keepDraft(token('админ', 1), draft)
  assert.deepEqual(takeDraft(token('админ', 2)), draft)
  assert.equal(takeDraft(token('админ', 2)), null)

  keepDraft(token('admin', 1), draft)
  assert.equal(takeDraft(token('other', 2)), null)
  assert.equal(takeDraft(token('admin', 3)), null)

  // вышли сами, правки не было, токен не разобрать
  keepDraft(token('admin', 1), draft)
  clearDraft()
  assert.equal(takeDraft(token('admin', 2)), null)
  keepDraft(token('admin', 1), { names: null, resolvers: null })
  keepDraft('garbage', draft)
  keepDraft(null, draft)
  assert.equal(takeDraft(token('admin', 2)), null)
})
