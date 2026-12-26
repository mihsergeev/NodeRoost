#!/bin/bash
# Хостовый сторож NodeRoost (dead-man's-switch, вне docker).
#
# Панель не может сама сообщить о собственной смерти по своему же каналу, поэтому
# нужен наблюдатель ВНЕ её процесса. Этот скрипт читает «пульс», который панель
# пишет раз в минуту в <установка>/data/heartbeat (backend/app/heartbeat.py),
# и НЕЗАВИСИМО шлёт в Telegram/webhook, если:
#   • пульс протух (>MAX_AGE) — контейнер/БД мертвы или зависли;
#   • alerts_ok=0 — self-тест канала алертов панели не прошёл.
# Креды (токен/чат/зеркало) берёт из самого пульса — достучится даже когда панель
# и БД уже не отвечают. Алертит только на переходе (без спама).
# Задержку тревоги (down_delay, минуты) тоже берет из пульса: это та же настройка
# «Не будить, если лежит меньше N минут», что и у алертов о серверах в панели.
# Короткие провалы связи на ночных работах тогда не будят и сторож.
#
# ops/install.sh ставит сторож сам (cron каждые 5 минут). Вручную — от root:
#   ops/install-alert-helper.sh
#   install -D -m755 ops/panel-watchdog.sh /lib65/noderoost/panel-watchdog.sh
#   sed -i 's|^APP_ROOT=.*|APP_ROOT="/путь/к/установке"|' /lib65/noderoost/panel-watchdog.sh
#   echo '*/5 * * * * root /lib65/noderoost/panel-watchdog.sh' > /etc/cron.d/noderoost-watchdog
#   chmod 644 /etc/cron.d/noderoost-watchdog
# Путь к панели обязателен: без него сторож не найдёт пульс и будет звать на помощь
# по живой панели. (Скрипт — в /lib65, т.к. /usr исключён из бэкапа; cron — в /etc.)

set -u
# Корень установки. Этот скрипт ставится в /lib65/noderoost — то есть вне каталога
# панели, и вычислить путь «от себя» нельзя: получится /lib65. Установщик
# подставляет сюда реальный каталог; если панель переехала, поправьте строку.
APP_ROOT="${NODEROOST_APP:-/opt/noderoost}"
# Запуск прямо из ops/, без установки: берём соседний каталог, если он похож на
# установку панели.
if [ ! -f "$APP_ROOT/compose.yml" ]; then
    _near="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd || true)"
    [ -n "${_near:-}" ] && [ -f "$_near/compose.yml" ] && APP_ROOT="$_near"
fi
HB="${NODEROOST_HEARTBEAT:-$APP_ROOT/data/heartbeat}"
STATE=/lib65/noderoost/watchdog.state
# Запасное место для состояния (tmpfs): на полном диске основное не записать, счетчик
# проверок не рос, и сторож молчал как раз тогда, когда база умирала без места.
SPARE=/run/noderoost-watchdog.state
# Замок тоже в /run: после сбоя диска корень становится доступен только на чтение,
# и сторож выходил, не взглянув на пульс.
LOCK=/run/noderoost-watchdog.lock
MAX_AGE="${NODEROOST_HB_MAX_AGE:-600}"
STRIKES="${NODEROOST_WD_STRIKES:-2}"          # проверок ПОДРЯД с проблемой до тревоги

# Блокировка не дает второму запуску прочитать старое состояние во время отправки.
mkdir -p "$(dirname "$STATE")" 2>/dev/null || true
# Только root: открыв файл, любой пользователь держал бы замок, и сторож молчал бы.
( umask 077; : >> "$LOCK" ) && chmod 600 "$LOCK" && exec 9>>"$LOCK" || exit 1
flock -n 9 || exit 0
NOW=$(date +%s)

val(){ grep -m1 "^$1=" "$HB" 2>/dev/null | cut -d= -f2-; }

send(){
  local helper=/lib65/scripts/noderoost/send-host-alert.py
  [ ! -f "$(dirname "$0")/send-host-alert.py" ] || helper="$(dirname "$0")/send-host-alert.py"
  printf '%s' "$1" | timeout 30s python3 -Es "$helper" "$HB"
}

problem=""
kind=down
ts=0
if [ ! -f "$HB" ]; then
  problem="файл пульса отсутствует — панель не пишет heartbeat (не запущена?)"
else
  ts=$(val ts); ok=$(val alerts_ok)
  # Арифметика bash раскрывает индекс массива, и подстановка команд внутри него
  # ВЫПОЛНЯЕТСЯ: ts=y[$(...)] выполнило бы команду от root на хосте. Пульс пишет
  # контейнер, поэтому пускаем в $(( )) только цифры.
  case "$ts" in ''|*[!0-9]*) ts=0;; esac
  ts=$((10#$ts))  # с нулем впереди прочиталось бы как восьмеричное
  age=$(( NOW - ts ))
  if [ "$ts" -eq 0 ] || [ "$age" -gt "$MAX_AGE" ]; then
    problem="панель молчит ${age}с (>${MAX_AGE}с) — контейнер/БД мертвы или зависли"
  elif [ "$age" -lt "-$MAX_AGE" ]; then
    # Часы ушли назад: по такому пульсу мертвую панель от живой не отличить.
    problem="пульс панели из будущего (на $(( -age ))с) — проверьте часы сервера"
    ts=0
  elif [ "$ok" = "0" ]; then
    kind=channel
    problem="панель жива, но проверка канала алертов не прошла"
  fi
fi

panel=$(val panel); [ -z "$panel" ] && panel="$(hostname)"
# Минуты до тревоги. Только цифры и не длиннее суток: значение идет в $(( )).
delay=$(val down_delay)
case "$delay" in ''|*[!0-9]*) delay="${NODEROOST_WD_DELAY_MIN:-0}";; esac
case "$delay" in ''|*[!0-9]*) delay=0;; esac
[ "${#delay}" -le 4 ] && [ "$delay" -le 1440 ] || delay=1440
delay=$((10#$delay))  # «0030» иначе прочиталось бы как восьмеричное
tag="🚑 NodeRoost watchdog [$panel]"

# Состояние хранит открытую тревогу, число последовательных проблем и время
# первой из них (для задержки). Состояние прежних версий из двух строк читается
# как раньше, а время начала тогда отсчитывается от текущего запуска.
READ=$STATE
[ ! -f "$SPARE" ] || [ -L "$SPARE" ] || READ=$SPARE
alerted=$(sed -n 1p "$READ" 2>/dev/null)
case "$alerted" in problem|channel) ;; *) alerted=ok;; esac
strikes=$(sed -n 2p "$READ" 2>/dev/null)
case "$strikes" in ''|*[!0-9]*) strikes=0;; esac
since=$(sed -n 3p "$READ" 2>/dev/null)
case "$since" in ''|*[!0-9]*) since=0;; esac
[ "${#since}" -le 12 ] || since=0

save_to(){
  local pending
  pending=$(mktemp "$1.XXXXXX") || return 1
  if ! printf '%s\n%s\n%s\n' "$alerted" "$strikes" "$since" > "$pending" || ! mv -fT -- "$pending" "$1"; then
    rm -f -- "$pending"
    return 1
  fi
}
save_state(){
  if save_to "$STATE" 2>/dev/null; then rm -f -- "$SPARE"; else save_to "$SPARE"; fi
}

if [ -n "$problem" ]; then
  strikes=$((strikes + 1))
  { [ "$since" -gt 0 ] && [ "$since" -le "$NOW" ]; } || since=$NOW
  held=$(( NOW - since ))
  # Панель молчит с последнего пульса, а не с момента, когда это заметил сторож.
  if [ "$kind" = down ] && [ "$ts" -gt 0 ] && [ $(( NOW - ts )) -gt "$held" ]; then
    held=$(( NOW - ts ))
  fi
  if [ "$strikes" -ge "$STRIKES" ] && [ "$held" -ge $(( delay * 60 )) ]; then
    if [ "$kind" = channel ] && [ "$alerted" = ok ]; then
      # Запрос мог дойти, даже если ответ потерян. Одной попытки за сбой
      # канала достаточно. Сохраняем ее до обращения к отправителю.
      alerted=channel
      save_state || exit 1
      send "$tag: $problem" || true
      exit 0
    elif [ "$kind" = down ] && [ "$alerted" != problem ]; then
      # При недоступной панели сохраняем повторную отправку до подтверждения.
      if send "$tag: $problem"; then alerted=problem; fi
    fi
  fi
else
  strikes=0
  since=0
  if [ "$alerted" = channel ]; then
    alerted=ok
    save_state || exit 1
    send "✅ NodeRoost watchdog [$panel]: канал алертов снова работает." || true
    exit 0
  elif [ "$alerted" = problem ]; then
    if send "✅ NodeRoost watchdog [$panel]: панель снова в норме."; then alerted=ok; fi
  fi
fi
save_state
