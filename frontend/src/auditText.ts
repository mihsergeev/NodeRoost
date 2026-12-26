// Подробности журнала на английском: сервер пишет их по-русски, а в базе они уже
// лежат строкой. Имена и заметки не трогаем, заменяем только известные обороты.
const RULE_PARTS: [RegExp, string][] = [
  [/^([+~-]) нода (\S+)(?= → )/, '$1 node $2'],
  [/^([+~-]) любой(?= → )/, '$1 anyone'],
  [/^([+~-]) все серверы(?= → )/, '$1 all servers'],
  [/ → нода (\S+)(?= : )/, ' → node $1'],
  [/ → любой(?= : )/, ' → anyone'],
  [/ → все серверы(?= : )/, ' → all servers'],
  [/ → интернет(?= : )/, ' → internet'],
  [/ : все порты(?= до |$| \()/, ' : all ports'],
  [/ до (\d\d)\.(\d\d)\.(\d{4}) (\d\d:\d\d) UTC(?=$| \()/, ' until $3-$2-$1 $4 UTC'],
  [/^и еще (\d+)$/, 'and $1 more'],
]

const DETAILS: [RegExp, string][] = [
  [/^через ноду (\S+)$/, 'via node $1'],
  [/^релиз (\d+), нод: (\d+)$/, 'release $1, nodes: $2'],
  [/^релиз (\d+)$/, 'release $1'],
  [/^показана команда установки с токеном$/, 'install command with the token was shown'],
  [/^выдан новый токен агента$/, 'new agent token issued'],
  [/^маршруты: нет; /, 'routes: none; '],
  [/^маршруты: /, 'routes: '],
  [/; exit: да$/, '; exit: yes'],
  [/; exit: нет$/, '; exit: no'],
  [/^(\d+) неудачных попыток$/, '$1 failed attempts'],
  [/^без кода, устройство запомнено$/, 'no code, remembered device'],
  [/^(\d+) дней$/, 'days: $1'],
  [/^всегда$/, 'forever'],
  [/^выключено, устройства забыты$/, 'off, devices forgotten'],
  [/^ошибка: /, 'error: '],
  [/^машина на id принята: настройки прежней машины сняты$/, 'machine accepted: settings of the previous one removed'],
  [/^настройки пропавшей ноды сняты вручную$/, 'settings of the missing node removed by hand'],
  [/^обновлено: (\d+)$/, 'updated: $1'],
  [/^на (\d+) лет$/, 'years: $1'],
  [/^включена$/, 'on'],
  [/^выключена$/, 'off'],
  [/ \(выкл\)(?=,|$)/g, ' (off)'],
  [/^выключено(?=;|$)/, 'off'],
  [/; задержка (\d+) мин$/, '; delay $1 min'],
  [/^пусто$/, 'empty'],
  [/^id достался другой машине \(machineKey не совпал\): .*$/, 'the id went to another machine (machineKey differs): rights of the previous node closed, its settings wait until the machine is accepted'],
  [/^исчезли разом (\d+) нод при (\d+) в сети: .*$/, '$1 nodes disappeared at once with $2 in the network: references kept, check headscale'],
  [/^нода удалена в headscale мимо панели: .*$/, 'node deleted in headscale bypassing the panel: its rules, notes, directions, agent and names removed'],
]

const apply = (s: string, list: [RegExp, string][]) => list.reduce((out, [re, en]) => out.replace(re, en), s)

export function auditDetail(detail: string, lang: string): string {
  // записи до 0.39: «1 правил: …»
  const s = detail.replace(/^(\d+) правил(?=:|$)/, 'правил: $1')
  if (lang !== 'en') return s
  const rules = /^правил: (\d+)(?:: ([\s\S]*))?$/.exec(s)
  if (!rules) return apply(s, DETAILS)
  const lines = rules[2]?.split('; ').map((line) => apply(line, RULE_PARTS)).join('; ')
  return `rules: ${rules[1]}${lines ? `: ${lines}` : ''}`
}
