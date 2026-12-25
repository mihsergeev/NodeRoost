import assert from 'node:assert/strict'
import { test } from 'node:test'
import { auditDetail } from '../src/auditText.ts'
import { mergeRows } from '../src/dnsrows.ts'

const row = (name, ip = '', extra = {}) => ({ name, node_id: '', ip, enabled: true, cert: false, ...extra })

test('names typed here survive names saved in another window', () => {
  const base = [row('a', '10.0.0.1'), row('b', '10.0.0.2'), row('c', '10.0.0.3')]
  // здесь: a изменили, b не трогали, c убрали, добавили new
  const mine = [row('a', '10.0.0.9'), row('b', '10.0.0.2'), row('new', '10.0.0.4')]
  // там: b изменили, добавили other
  const theirs = [row('a', '10.0.0.1'), row('b', '10.0.0.7'), row('c', '10.0.0.3'), row('other', '10.0.0.8')]
  assert.deepEqual(mergeRows(base, mine, theirs), [
    row('a', '10.0.0.9'), row('b', '10.0.0.7'), row('new', '10.0.0.4'), row('other', '10.0.0.8'),
  ])
  // снятое там и не тронутое здесь не возвращается
  assert.deepEqual(mergeRows(base, base, [row('a', '10.0.0.1')]), [row('a', '10.0.0.1')])
  // сохранилось без ответа: повторная правка поверх своей же записи
  assert.deepEqual(mergeRows([], [row('three')], [row('two')]), [row('three'), row('two')])
})

test('log details are readable in English and names stay as they are', () => {
  const ru = 'правил: 2: + нода 7 → все серверы : все порты до 25.12.2026 10:00 UTC (до обеда); - lap → #web : 80; и еще 3'
  assert.equal(
    auditDetail(ru, 'en'),
    'rules: 2: + node 7 → all servers : all ports until 2026-12-25 10:00 UTC (до обеда); - lap → #web : 80; and 3 more',
  )
  assert.equal(auditDetail('1 правил: + a → b : 80', 'ru'), 'правил: 1: + a → b : 80')
  assert.equal(auditDetail('через ноду 4', 'en'), 'via node 4')
  assert.equal(auditDetail('маршруты: нет; exit: да', 'en'), 'routes: none; exit: yes')
})

test('server notes added to the log later are translated too', () => {
  assert.equal(auditDetail('выключено; задержка 30 мин', 'en'), 'off; delay 30 min')
  assert.equal(auditDetail('telegram; задержка 5 мин', 'en'), 'telegram; delay 5 min')
  assert.equal(auditDetail('пусто', 'en'), 'empty')
  assert.equal(auditDetail('на 20 лет', 'en'), 'years: 20')
  assert.match(auditDetail('исчезли разом 4 нод при 9 в сети: ссылки оставлены, проверьте headscale', 'en'), /^4 nodes .* 9 /)
})
