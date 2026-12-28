"""Агент ноды: маршруты и exit задаются в панели, нода применяет их сама.

Зачем: headscale умеет только ОДОБРЯТЬ маршруты. Заставить ноду их анонсировать
(`tailscale set --advertise-routes=…`) он не может — это настройка клиента, и
канала «панель → нода» у headscale нет. Поэтому канал делаем сами, тем же
способом: на ноде systemd-таймер раз в минуту тянет с панели желаемое состояние
по токену и применяет его.

Формат состояния намеренно `key=value`, а не JSON: агент — POSIX sh, и разбор
JSON в нём получается хрупким (sed по кавычкам ломается на первом же пробеле).
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re

# Подписанный релиз скрипта: манифест, подпись и публичный ключ. Кладёт сюда
# agent-signing/release.py, приватного ключа на сервере панели НЕТ и быть не
# должно — в этом весь смысл: панель раздаёт подписанное, но не подписывает.
DIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_dist")

TEMPLATE = r"""#!/bin/sh
# Подавления истории здесь НЕТ намеренно. Скрипт доставляется через `curl … | sh`,
# то есть исполняется неинтерактивным шеллом, у которого истории нет вовсе, а токен
# в историю попадает из URL, который админ набирает руками — телом скрипта на это
# не повлиять. При этом `set +o history` тут был активно вреден: `set` — специальный
# встроенный оператор, и в dash (/bin/sh в Debian/Ubuntu) неизвестная опция роняет
# ВЕСЬ скрипт, причём молча, и `|| true` от этого не спасает.
# NodeRoost — агент ноды. Раз в минуту спрашивает панель, какие маршруты
# анонсировать и быть ли exit-нодой, и применяет это через tailscale set.
# Запускать под root ОДИН раз. Дальше всё управляется галками в панели.
set -e
STATE_URL="@@STATE_URL@@"
# Токен и базовый адрес - из того же STATE_URL, без отдельного плейсхолдера:
# старый агент при самообновлении подставляет только четыре известных ему поля,
# и пятое осталось бы пустым на всех нодах сразу после обновления.
AGENT_TOKEN="${STATE_URL##*/}"
# В пути остается заглушка: сам токен едет заголовком, иначе он попадает
# в access-лог каждого прокси по дороге, а ходим мы раз в минуту.
API_URL="${STATE_URL%/*}/-"
DIR=/lib65/noderoost-agent
command -v systemctl >/dev/null 2>&1 || {
  echo "NodeRoost: агенту нужен systemd, на этой машине его нет - не ставлю." >&2
  exit 1
}
mkdir -p "$DIR"
# Только root: в apply.sh зашит адрес состояния, а в нём - токен агента. С
# правами 0755 его читал любой пользователь на машине, а токен позволяет
# заказать сертификат на внутреннее имя этой ноды, подписанный корнем панели.
chmod 700 "$DIR"

command -v curl >/dev/null 2>&1 || {
  echo "NodeRoost: ставлю curl…"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq && apt-get install -y curl >/dev/null
}

# Пишем рядом и подменяем одним mv: оборванная запись (кончилось место, процесс
# убит) оставляла обрезанный apply.sh, который таймер запускал каждую минуту, а
# починить его сам агент уже не мог.
cat > "$DIR/apply.sh.new" <<EOF
#!/bin/sh
# Версия САМОГО скрипта. Панель присылает в состоянии свою (script=…): не сошлись
# — значит на ноде агент от прошлого релиза, и новые возможности (например
# сертификаты) он просто не понимает. Раньше это выяснялось только тем, что
# «ничего не происходит», причём молча — панель ждала от ноды того, чего её агент
# делать не умеет.
SCRIPT_V="@@SCRIPT_V@@"
# Адрес без токена и сам токен. Запекает setup.sh при установке.
API="$API_URL"
TOK="$AGENT_TOKEN"
# Полный адрес с токеном нужен ровно в одном месте - подставить в новый
# шаблон при самообновлении. В запросы он больше не уходит.
SELF_URL="$STATE_URL"
# Заголовок с токеном одной строкой, чтобы не повторять его у каждого curl.
AUTH="X-NodeRoost-Agent: \$TOK"
# Читаем заголовок через stdin curl: секрет не виден в argv и журналах.
agent_curl() {
  # Потолок и на размер файла: curl до 8.4 не считает --max-filesize, пока ответ
  # идет без длины, и диск заполнялся бы до конца таймаута.
  printf 'header = "%s"\\n' "\$AUTH" | (ulimit -c 0; ulimit -f 4200; curl -K - \${PCONN:+--resolve "\$PCONN"} "\$@")
}
# Адреса панели, когда имя не разрешается (см. panel_route): хост:порт:адрес,адрес
PCONN=""
# Публичный ключ подписи релизов и номер установленного релиза. Ключ вшивается
# ОДИН РАЗ — сейчас, когда установку запустил человек. Дальше нода принимает
# обновление, только если оно подписано этим ключом: захваченная панель своего
# скрипта не подсунет, потому что приватного ключа на её сервере нет.
AGENT_PUB_B64="@@PUBKEY@@"
AGENT_RELEASE="@@RELEASE@@"
# Тянет желаемое состояние с панели и применяет, ТОЛЬКО если оно изменилось —
# иначе tailscale set дёргался бы каждую минуту без нужды.
set -e
# Прогоны не пересекаются: установка запускает агента сама, а таймер в ту же
# секунду поднимает второй, и оба правили маршруты и состояние одновременно.
# Второй ждет первого. Дескриптор 9 не должен утечь в процессы, которые живут
# дольше прогона (хук сертификатов, самообновление): они держали бы замок.
# Каталог агента доступен только для чтения (сбой диска): замок в /run, иначе прогон
# обрывался здесь, до правил для входящих, и сервер с выходом молчал снаружи.
LOCK="$DIR/.lock"
( : >> "\$LOCK" ) 2>/dev/null || LOCK=/run/noderoost-agent.lock
exec 9>> "\$LOCK"
# Установка ждет дольше любого прогона (TimeoutStartSec) и о неудаче говорит:
# иначе она отчиталась бы об успехе, ничего не применив.
LOCK_WAIT=60
[ "\${1:-}" != force ] || LOCK_WAIT=330
while command -v flock >/dev/null 2>&1; do
  RC=0; flock -n 9 2>/dev/null || RC=\$?
  # 1 - замок занят. Прочее - блокировок здесь нет вовсе: работаем без замка,
  # пропуск каждого прогона навсегда оставил бы ноду без агента.
  [ "\$RC" = 1 ] || break
  if [ "\$LOCK_WAIT" -le 0 ]; then
    echo "NodeRoost: прошлый прогон агента еще идет - пропускаю этот" >&2
    [ "\${1:-}" != force ] || exit 1
    exit 0
  fi
  sleep 1; LOCK_WAIT=\$((LOCK_WAIT - 1))
done
# Установка просит применить состояние заново, даже если оно то же. Стираем под
# замком: прогон, шедший в этот момент, иначе успел бы записать прежнее.
# И отчитаться заново: токен могли сменить, и панель о прежних отчетах забыла.
[ "\${1:-}" != force ] || rm -f "$DIR/state" "$DIR/reported" "$DIR/reported-release"
# Диск полон - systemd дает службе пустой /tmp только для чтения. /run в памяти.
TMPD=\$(mktemp -d 2>/dev/null || mktemp -d -p /run)
# Каталог, а не одиночный файл: производные имена (\$TMP.ca, \$TMP.crt) mktemp
# не защищает - они предсказуемы, общий /tmp читаем всем, а между созданием
# и записью стоят сетевые запросы. В своём каталоге подменять нечего.
trap 'rm -rf "\$TMPD"' EXIT
# По сигналу выходим. Без exit прогон шел дальше уже без своих файлов, читал
# задание как пустое и снимал с ноды маршруты и выход, а отметка «применено»
# оставалась прежней, и следующие прогоны их не возвращали.
trap 'exit 143' INT TERM HUP
TMP="\$TMPD/state"
# Демон не запущен — значит, его остановили намеренно. Не поднимаем и не шумим.
systemctl is-active --quiet tailscaled 2>/dev/null || {
  command -v systemctl >/dev/null 2>&1 && exit 0
}
# --- адрес панели мимо принудительного выхода ---
# При принудительном выходе (use_exit) весь трафик ноды идет через шлюз, в том
# числе опрос панели. Умер шлюз - агент теряет панель, а снять выход из панели
# уже нельзя: нода этого не услышит. Поэтому адреса панели держим в основной
# таблице маршрутов: ip rule с приоритетом PANEL_PRIO, раньше правил Tailscale
# (5210-5270) и отдельно от правила разметки входящих (5200) - свои правила
# так снимаются целиком по приоритету. Обновляем каждый запуск: адрес панели
# мог смениться, а после перезагрузки правил нет вовсе, хотя выход Tailscale
# помнит сам. Файл panel-route - признак, что правила нужны, и последнее
# записанное в журнал состояние (пишем только перемены, без адресов и имени).
PANEL_PRIO=5190
panel_route_clear() {
  while ip -4 rule del priority \$PANEL_PRIO 2>/dev/null; do :; done
  while ip -6 rule del priority \$PANEL_PRIO 2>/dev/null; do :; done
}
panel_route() {
  PH=\${API#*://}; PH=\${PH%%/*}; PH=\${PH##*@}
  case "\$PH" in
    \[*) PH=\${PH#\[}; PH=\${PH%%\]*};;
    *:*:*) ;;
    *) PH=\${PH%%:*};;
  esac
  PADDR=""; PMESH=0
  if command -v getent >/dev/null 2>&1; then
    for A in \$( { getent ahostsv4 "\$PH"; getent ahostsv6 "\$PH"; } 2>/dev/null | awk '{print \$1}' | sort -u); do
      case "\$A" in
        ::ffff:*|127.*|::1|fe80:*|*[!0-9a-fA-F.:]*) continue;;
        *:*) F=-6;;
        *) F=-4;;
      esac
      # Панель внутри меша или в подсети, которую раздает узел меша: туда
      # трафик и так идет своим маршрутом Tailscale, а правило увело бы его
      # мимо туннеля.
      case "\$A" in
        100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*|fd7a:115c:a1e0:*)
          PMESH=1; continue;;
      esac
      if ip \$F route show table 52 match "\$A" 2>/dev/null | grep -v '^default' | grep -q 'dev tailscale0'; then
        PMESH=1; continue
      fi
      PADDR="\$PADDR \$A"
    done
  fi
  # Не разрешилось имя (DNS тоже мог уйти в мертвый шлюз) - берем адреса,
  # записанные в прошлый раз: после перезагрузки правил нет, и без них опрос
  # так и шел бы в шлюз. Старый адрес лучше, чем никакого. Те же адреса отдаем
  # curl: маршрута мало, имя он разрешал бы сам, через тот же мертвый шлюз.
  PSTALE=""
  if [ -z "\$PADDR" ] && [ "\$PMESH" != 1 ] && [ -s "$DIR/panel-addrs" ]; then
    PADDR=\$(cat "$DIR/panel-addrs"); PSTALE=1
  fi
  if [ -n "\$PADDR" ]; then
    panel_route_clear
    N=0
    for A in \$PADDR; do
      case "\$A" in
        *[!0-9a-fA-F.:]*) ;;
        *:*) ip -6 rule add to "\$A/128" lookup main priority \$PANEL_PRIO 2>/dev/null && N=\$((N + 1));;
        *) ip -4 rule add to "\$A/32" lookup main priority \$PANEL_PRIO 2>/dev/null && N=\$((N + 1));;
      esac
      case "\$A" in *:*) A="[\$A]";; esac
      PCONN="\${PCONN:+\$PCONN,}\$A"
    done
    if [ -n "\$PSTALE" ]; then
      PP=\${API#*://}; PP=\${PP%%/*}
      case "\$PP" in *:*) PP=\${PP##*:};; *) PP=443; case "\$API" in http:*) PP=80;; esac;; esac
      PCONN="\$PH:\$PP:\$PCONN"
      PNOTE="адрес панели не определен - оставлен прежний маршрут мимо выхода (адресов: \$N)"
    else
      PCONN=""
      # Только перемену: на полном диске запись стерла бы и прежние адреса.
      [ "\$(printf '%s\\n' \$PADDR)" = "\$(cat "$DIR/panel-addrs" 2>/dev/null)" ] \
        || printf '%s\\n' \$PADDR > "$DIR/panel-addrs"
      PNOTE="панель доступна мимо принудительного выхода (адресов: \$N)"
    fi
  elif [ "\$PMESH" = 1 ]; then
    panel_route_clear; rm -f "$DIR/panel-addrs"
    PNOTE="панель внутри сети - отдельный маршрут к ней мимо выхода не нужен"
  else
    PNOTE="адрес панели не определен - маршрут к ней мимо выхода не поставлен"
  fi
  if [ "\$PNOTE" != "\$(cat "$DIR/panel-route" 2>/dev/null)" ]; then
    echo "NodeRoost: \$PNOTE" >&2
    printf '%s\\n' "\$PNOTE" > "$DIR/panel-route"
  fi
}
# --- сохранение публичного inbound при принудительном выходе (connmark) ---
# При --exit-node дефолтный маршрут уходит в туннель, и ОТВЕТЫ на входящие
# соединения тоже → сервер становится недоступен по своему внешнему IP. Помечаем
# входящие соединения conntrack'ом и заворачиваем их ответы в main-таблицу (прямой
# выход через eth0), мимо exit; весь ИСХОДЯЩИЙ трафик при этом идёт через шлюз.
# Правила iptables/ip rule НЕ персистентны — ставим их КАЖДЫЙ запуск (идемпотентно)
# и ДО опроса: после перезагрузки выход Tailscale помнит сам, а панель может не
# отвечать, и сервер иначе молчал бы снаружи, пока она не вернется.
MARK=0x1
# Соединения к самому серверу не из туннеля: и с других интерфейсов ответ идет
# обычным маршрутом. Tailscale оставляет мимо выхода только подсети интерфейсов, и
# сеть за вторым роутером теряла сервер. Транзит не трогаем: он идет через выход.
TO_US="! -i tailscale0 -m addrtype --dst-type LOCAL -m conntrack --ctstate NEW -j CONNMARK --set-mark \$MARK/\$MARK"
# Снять свои правила разметки одного семейства: \$1 - iptables или ip6tables,
# \$2 - WAN, чье правило оставить (пусто - снять все, вместе с OUTPUT).
# Интерфейсы берем из самих правил, а не из текущего маршрута по умолчанию: WAN
# мог смениться или пропасть (IPv6 по RA), и правило старого интерфейса иначе
# висело бы до перезагрузки. Удаляем только точную форму своего правила.
connmark_clear() {
  command -v "\$1" >/dev/null 2>&1 || return 0
  for IF in \$("\$1" -t mangle -S PREROUTING 2>/dev/null | awk '/CONNMARK/ && /--ctstate NEW/ {for(i=1;i<NF;i++)if(\$i=="-i")print \$(i+1)}' | sort -u); do
    [ "\$IF" = "\$2" ] && continue
    while "\$1" -t mangle -D PREROUTING -i "\$IF" -m conntrack --ctstate NEW -j CONNMARK --set-mark \$MARK/\$MARK 2>/dev/null; do :; done
  done
  for IF in \$("\$1" -t mangle -S PREROUTING 2>/dev/null | awk '/--restore-mark/ && /! -i / {for(i=1;i<NF;i++)if(\$i=="-i")print \$(i+1)}' | sort -u); do
    [ "\$IF" = "\$2" ] && continue
    while "\$1" -t mangle -D PREROUTING ! -i "\$IF" -m conntrack --ctstate ESTABLISHED,RELATED -j CONNMARK --restore-mark --nfmask \$MARK --ctmask \$MARK 2>/dev/null; do :; done
  done
  [ -z "\$2" ] || return 0
  while "\$1" -t mangle -D PREROUTING \$TO_US 2>/dev/null; do :; done
  while "\$1" -t mangle -D OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j CONNMARK --restore-mark --nfmask \$MARK --ctmask \$MARK 2>/dev/null; do :; done
}
# Поставить правила разметки: \$1 - iptables или ip6tables, \$2 - WAN. OUTPUT - ответы
# самой машины, третье правило - ответы контейнеров и проброшенных портов: они
# идут транзитом, мимо OUTPUT, и без метки уходили в шлюз.
connmark_set() {
  # OUTPUT первым: без iptables Tailscale создает эту таблицу сам, и цепочку OUTPUT
  # поставленный позже iptables в ней не понимает. PREROUTING при этом добавлялось,
  # но не читалось обратно, и каждый прогон оставлял еще одно правило.
  { "\$1" -t mangle -C OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j CONNMARK --restore-mark --nfmask \$MARK --ctmask \$MARK >/dev/null 2>&1 \
    || "\$1" -t mangle -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j CONNMARK --restore-mark --nfmask \$MARK --ctmask \$MARK 2>/dev/null; } \
  && { "\$1" -t mangle -C PREROUTING -i "\$2" -m conntrack --ctstate NEW -j CONNMARK --set-mark \$MARK/\$MARK >/dev/null 2>&1 \
    || "\$1" -t mangle -A PREROUTING -i "\$2" -m conntrack --ctstate NEW -j CONNMARK --set-mark \$MARK/\$MARK 2>/dev/null; } \
  && { "\$1" -t mangle -C PREROUTING ! -i "\$2" -m conntrack --ctstate ESTABLISHED,RELATED -j CONNMARK --restore-mark --nfmask \$MARK --ctmask \$MARK >/dev/null 2>&1 \
    || "\$1" -t mangle -A PREROUTING ! -i "\$2" -m conntrack --ctstate ESTABLISHED,RELATED -j CONNMARK --restore-mark --nfmask \$MARK --ctmask \$MARK 2>/dev/null; } || return 1
  # Без этого правила (нет модуля addrtype) работает все, кроме сетей за вторым роутером.
  "\$1" -t mangle -C PREROUTING \$TO_US >/dev/null 2>&1 || "\$1" -t mangle -A PREROUTING \$TO_US 2>/dev/null || true
}
# Строгая проверка обратного пути (rp_filter=1, так настроен RHEL и его клоны): с
# выходом через шлюз маршрут к клиенту ведет в туннель, и ядро выбрасывает входящий
# пакет раньше наших правил. Действует большее из значений all и интерфейса,
# поэтому ослабляем только WAN и интерфейсы, за которыми есть другие сети, а
# прежнее запоминаем. \$1 - интерфейс.
rp_loose() {
  RPF=/proc/sys/net/ipv4/conf/\$1/rp_filter
  RP=\$(cat "\$RPF" 2>/dev/null) || return 0
  RPALL=\$(cat /proc/sys/net/ipv4/conf/all/rp_filter 2>/dev/null)
  case "\$RP\$RPALL" in *2*) return 0;; *1*) ;; *) return 0;; esac
  grep -qs "^\$1 " "$DIR/rp-filter" || echo "\$1 \$RP" >> "$DIR/rp-filter"
  { echo 2 > "\$RPF"; } 2>/dev/null
}
rp_restore() {
  [ -f "$DIR/rp-filter" ] || return 0
  while read -r IF RP; do
    case "\$RP" in 0|1) { echo "\$RP" > "/proc/sys/net/ipv4/conf/\$IF/rp_filter"; } 2>/dev/null || true;; esac
  done < "$DIR/rp-filter"
  rm -f "$DIR/rp-filter"
}
# \$1 - пусто: выхода нет, правила снять. INBOUND_BAD=1 - правила не встали, и с
# включенным выходом сервер перестал бы отвечать по внешнему адресу.
INBOUND_BAD=""
inbound_rules() {
  INBOUND_BAD=""
  WAN=\$(ip -4 route show table main default 2>/dev/null | awk '{for(i=1;i<=NF;i++)if(\$i=="dev")print \$(i+1)}' | head -1)
  while ip rule del fwmark \$MARK/\$MARK table main priority 5200 2>/dev/null; do :; done
  if [ -n "\$1" ] && [ -n "\$WAN" ]; then
    ip rule add fwmark \$MARK/\$MARK table main priority 5200 || INBOUND_BAD=1
    if connmark_set iptables "\$WAN"; then connmark_clear iptables "\$WAN"; else INBOUND_BAD=1; fi
    rp_loose "\$WAN" || INBOUND_BAD=rp
    for IF in \$(ip -4 route show table main 2>/dev/null | awk '/ via / {for(i=1;i<NF;i++)if(\$i=="dev")print \$(i+1)}' | sort -u); do
      [ "\$IF" = "\$WAN" ] || rp_loose "\$IF" || true
    done
  else
    connmark_clear iptables ""
  fi
  [ -n "\$1" ] || rp_restore
  # То же для IPv6: выход Tailscale уводит в туннель и ::/0, и ответы на входящие
  # по IPv6 иначе тоже уходили бы в шлюз. Свой WAN (IPv6 может идти через другой
  # интерфейс), свое правило ip -6 rule. Нет IPv6-маршрута по умолчанию или
  # ip6tables - правил нет, остатки прошлых прогонов снимаются.
  WAN6=\$(ip -6 route show table main default 2>/dev/null | awk '{for(i=1;i<=NF;i++)if(\$i=="dev")print \$(i+1)}' | head -1)
  while ip -6 rule del fwmark \$MARK/\$MARK table main priority 5200 2>/dev/null; do :; done
  if [ -n "\$1" ] && [ -n "\$WAN6" ] && command -v ip6tables >/dev/null 2>&1 \
    && connmark_set ip6tables "\$WAN6" \
    && ip -6 rule add fwmark \$MARK/\$MARK table main priority 5200 2>/dev/null; then
    connmark_clear ip6tables "\$WAN6"
  else
    connmark_clear ip6tables ""
    # Рядом с рабочим IPv4 это не отказ, а единственный адрес терять нельзя.
    [ -z "\$1" ] || [ -z "\$WAN6" ] || [ -n "\$WAN" ] || INBOUND_BAD=1
  fi
  return 0
}
# До опроса: если выход был включен, освежаем маршрут к панели заранее, иначе
# после перезагрузки опрос ушел бы в мертвый шлюз и до снятия выхода не дошло бы.
PANEL_DONE=""
if [ -f "$DIR/panel-route" ]; then
  inbound_rules on || true
  panel_route || true
  PANEL_DONE=1
fi
# Потолки на размер (--max-filesize) стоят у каждого скачивания: всё, что
# панель присылает ноде, умещается в десятки килобайт, а без потолка она может
# залить машине диск одним ответом - и это ещё до того, как содержимое кто-то
# начнёт проверять.
# В журнал попадают только числовые метрики: stderr curl может раскрыть адрес,
# токен или ответ прокси. Код curl сохраняем отдельно от HTTP, в том числе при
# обрыве уже начавшегося ответа 200: частичное состояние применять нельзя.
CURL_RC=0
POLL=\$(agent_curl -sS --max-time 15 --max-filesize 262144 -o "\$TMP" -w '%{http_code} %{time_total}' "\$API" 2>/dev/null) || CURL_RC=\$?
CODE=\${POLL%% *}
DURATION=\${POLL#* }
case "\$CODE" in [0-9][0-9][0-9]) ;; *) CODE=000;; esac
case "\$DURATION" in ''|*[!0-9.]*) DURATION=unknown;; esac
if [ "\$CURL_RC" != 0 ] || [ "\$CODE" != 200 ]; then
  echo "NodeRoost: опрос панели не выполнен (curl_rc=\$CURL_RC http_status=\$CODE duration_s=\$DURATION)" >&2
fi
# Временный сбой не прерывает установку под set -e и не отключает таймер:
# следующая попытка придёт по OnUnitActiveSec. HTTP-ошибки тоже повторяем.
[ "\$CURL_RC" = 0 ] || { rm -f "\$TMP"; exit 0; }
# Потолок на каждый вызов tailscale: зависший демон держал бы прогон агента
# бесконечно, и таймер (OnUnitActiveSec считает от конца прогона) больше его не
# запускал. Сорвался по таймауту - set -e прерывает прогон, состояние не
# сохраняется, и следующий запуск повторит. Нет timeout - зовем как раньше:
# прогон целиком все равно ограничен TimeoutStartSec юнита.
TS_LIMIT=""
command -v timeout >/dev/null 2>&1 && TS_LIMIT="timeout 60"
# 404: такого узла панель больше не знает (его удалили).
if [ "\$CODE" = 404 ]; then
  rm -f "\$TMP"
  # Удаленную ноду сеть отключила, а выход через шлюз Tailscale держит и дальше: сервер
  # оставался без интернета. По одному 404 не снимаем: так же панель отвечает и на
  # перевыпущенный токен, а нода при этом в сети.
  if [ -f "$DIR/panel-route" ] \
    && \$TS_LIMIT tailscale status --json --peers=false 2>/dev/null | grep -q '"BackendState": *"NeedsLogin"' \
    && \$TS_LIMIT tailscale set --exit-node=; then
    set +e
    inbound_rules ""
    panel_route_clear
    rm -f "$DIR/panel-route" "$DIR/panel-addrs" "$DIR/state"
    echo "NodeRoost: узел удален из сети - выход в интернет через шлюз снят" >&2
  fi
  echo "NodeRoost: панель больше не знает этот узел — агент можно удалить:" >&2
  echo "  Остановить опрос: systemctl disable --now noderoost-agent.timer" >&2
  exit 0
fi
[ "\$CODE" = 200 ] || { rm -f "\$TMP"; exit 0; }
# Мусор или оборванный ответ (без длины curl обрыва не видит): в целом есть обе строки.
grep -q '^routes=' "\$TMP" && grep -q '^script=' "\$TMP" || { rm -f "\$TMP"; exit 0; }

# --- обновление агента: ставим ТОЛЬКО подписанное ---
# Обновление запрашивает администратор в панели (update=<номер релиза> в
# состоянии), но доверия к панели здесь нет никакого: нода ставит новый скрипт,
# только если он подписан офлайн-ключом, публичная половина которого вшита сюда
# при установке — то есть тогда, когда установку запускал человек. Приватного
# ключа на сервере панели нет, поэтому захваченная панель своего кода не подсунет:
# максимум откажется обновлять. Откат назад тоже закрыт (номер релиза только
# вверх) — иначе можно было бы вернуть ноды на старый уязвимый релиз.
WANT_REL=\$(grep '^update=' "\$TMP" | cut -d= -f2-)
case "\$WANT_REL" in ''|*[!0-9]*) WANT_REL="";; esac
# Просят релиз, который уже стоит: панель о нем не знает (восстановлена из архива
# старше обновления). Отчитываемся заново.
[ -z "\$WANT_REL" ] || [ "\$WANT_REL" -gt "\$AGENT_RELEASE" ] || rm -f "$DIR/reported" "$DIR/reported-release"
# Провалившееся обновление не повторяем чаще раза в час: причина (не сошлась
# подпись или sha) сама собой не исчезнет, а качать манифест каждую минуту незачем.
# Отметка из будущего (часы спешили) не в счет.
STAMP="$DIR/.update-try"
LAST=\$(cat "\$STAMP" 2>/dev/null || echo 0)
NOW=\$(date +%s)
if [ -n "\$WANT_REL" ] && [ -n "\$AGENT_PUB_B64" ] && [ "\$WANT_REL" -gt "\$AGENT_RELEASE" ]    && { [ "\$(cat "$DIR/.update-rel" 2>/dev/null || echo 0)" != "\$WANT_REL" ] || [ \$((NOW - LAST)) -gt 3600 ] || [ "\$NOW" -lt "\$LAST" ]; }; then
  set +e
  echo "\$NOW" > "\$STAMP"; echo "\$WANT_REL" > "$DIR/.update-rel"
  # Свой каталог 0700: в нем окажется setup.sh с адресом состояния, а в адресе
  # токен. Не создался - обновление откладываем: иначе файлы легли бы в корень.
  UPD=\$(mktemp -d 2>/dev/null) && [ -d "\$UPD" ] || UPD=""
  if [ -z "\$UPD" ]; then
    echo "NodeRoost: обновление агента отложено - не создать временный каталог" >&2
  else
  printf '%s' "\$AGENT_PUB_B64" | base64 -d > "\$UPD/agent.pub" 2>/dev/null
  # Обрыв связи и отсутствие openssl - не подмена: о ней говорим, только когда
  # все скачано и проверять есть чем.
  if ! command -v openssl >/dev/null 2>&1; then
    echo "NodeRoost: обновление агента отложено - нет openssl, проверить подпись нечем" >&2
    rm -rf "\$UPD"
  elif ! { agent_curl -fsS --max-time 30 --max-filesize 65536 -o "\$UPD/manifest.json" "\$API/manifest" 2>/dev/null \
    && agent_curl -fsS --max-time 30 --max-filesize 65536 -o "\$UPD/manifest.sig" "\$API/manifest.sig" 2>/dev/null \
    && agent_curl -fsS --max-time 60 --max-filesize 2097152 -o "\$UPD/setup.tmpl" "\$API/setup.tmpl" 2>/dev/null; }; then
    echo "NodeRoost: обновление агента отложено - не скачалось с панели" >&2
    rm -rf "\$UPD"
  elif ! openssl dgst -sha256 -verify "\$UPD/agent.pub" -signature "\$UPD/manifest.sig" \
       "\$UPD/manifest.json" >/dev/null 2>&1; then
    echo "NodeRoost: ПОДПИСЬ ОБНОВЛЕНИЯ НЕВЕРНА — отказ (панель могла быть подменена)" >&2
    rm -rf "\$UPD"
  else
    REL=\$(sed -n 's/.*"release":\([0-9]*\).*/\1/p' "\$UPD/manifest.json")
    SUM=\$(sed -n 's/.*"script_sha256":"\([0-9a-f]*\)".*/\1/p' "\$UPD/manifest.json")
    GOT=\$(sha256sum "\$UPD/setup.tmpl" 2>/dev/null | cut -d' ' -f1)
    if [ "\$REL" = "\$WANT_REL" ] && [ -n "\$SUM" ] && [ "\$SUM" = "\$GOT" ]; then
      # Свои значения подставляем САМИ: ни адрес состояния, ни ключ подписи из
      # присланного файла не берём — иначе подпись защищала бы не то, что важно.
      # Имена плейсхолдеров склеиваем на лету: напиши их здесь целиком — панель
      # подставила бы значения прямо в эту строку, когда генерировала файл, и
      # обновлённый скрипт остался бы с незаполненными местами.
      P='@'; P="\$P\$P"
      # Адрес экранируем: символ | закрыл бы выражение sed, а & подставил бы
      # найденное - вместо рабочего скрипта на ноду лёг бы испорченный.
      URL_ESC=\$(printf '%s' "\$SELF_URL" | sed -e 's/[|&]/\\\\&/g')
      # Программа для sed - файлом в своем каталоге, а не аргументами: адрес
      # состояния с токеном в аргументах виден любому пользователю ноды через
      # ps, а с токеном заказывают сертификат на внутреннее имя этой ноды.
      # printf встроен в оболочку, его аргументы в списке процессов не видны.
      {
        printf 's|%sSTATE_URL%s|%s|\\n' "\$P" "\$P" "\$URL_ESC"
        printf 's|%sSCRIPT_V%s|%s|\\n' "\$P" "\$P" "\$(printf %s "\$SUM" | cut -c1-8)"
        printf 's|%sPUBKEY%s|%s|\\n' "\$P" "\$P" "\$AGENT_PUB_B64"
        printf 's|%sRELEASE%s|%s|\\n' "\$P" "\$P" "\$REL"
      } > "\$UPD/subst.sed"
      sed -f "\$UPD/subst.sed" "\$UPD/setup.tmpl" > "\$UPD/setup.sh"
      echo "NodeRoost: агент обновляется до релиза \$REL (был \$AGENT_RELEASE), подпись проверена" >&2
      rm -rf "\$TMPD"
      # exec, а не «запустить и выйти»: установщик перезаписывает ЭТОТ файл, а
      # оболочка читает скрипт порциями по ходу дела - после подмены смещение
      # чтения указывает в другой текст. Пока менялись только номер версии и
      # релиза, длина совпадала и это проходило случайно; любая правка шаблона
      # ломала бы обновление сразу на всех нодах. exec заменяет процесс.
      # Каталог обновления (в setup.sh лежит адрес состояния с токеном)
      # удаляем, когда установщик отработает.
      # Замок отпускаем: установщик сам запустит нового агента, и тот ждал бы нас.
      exec 9>&-
      exec sh -c 'sh "\$0/setup.sh"; rc=\$?; rm -rf "\$0"; exit \$rc' "\$UPD"
    fi
    echo "NodeRoost: обновление отклонено — манифест не сошёлся (релиз \$REL, sha \$SUM)" >&2
    rm -rf "\$UPD"
  fi
  fi
  set -e
fi

ROUTES=\$(grep '^routes=' "\$TMP" | cut -d= -f2-)
WANT_EXIT=\$(grep '^exit=' "\$TMP" | cut -d= -f2-)
# use_exit — принудительный выход: весь трафик ЭТОЙ ноды через указанный шлюз
# (его тайнет-IP). Это exit-node, а НЕ subnet-маршруты, поэтому на другие ноды не
# течёт. Пусто = не форсим. --exit-node-allow-lan-access, чтобы не потерять LAN.
USE_EXIT=\$(grep '^use_exit=' "\$TMP" | cut -d= -f2-)
# Брать ли DNS из меша. Пусто = панель не знает, и тогда не трогаем: нода могла
# быть подключена до появления выбора, а переключать ей резолвер молча — ровно та
# беда, от которой этот параметр и заведён. Значение только из двух слов.
MESH_DNS=\$(grep '^mesh_dns=' "\$TMP" | cut -d= -f2-)
case "\$MESH_DNS" in true|false) ;; *) MESH_DNS="";; esac

# Правила для входящих и маршрут к панели (inbound_rules и panel_route выше) - до
# tailscale set --exit-node ниже. Снимаем их, только когда выход точно снят: сразу
# после успешного tailscale set --exit-node= или если сохраненное состояние уже без
# выхода. Сними их раньше, а снятие выхода сорвись - опрос снова шел бы в шлюз, а
# сервер не отвечал бы по внешнему адресу.
set +e
if [ -n "\$USE_EXIT" ]; then
  [ -n "\$PANEL_DONE" ] || inbound_rules on
  [ -n "\$PANEL_DONE" ] || panel_route
elif [ ! -f "$DIR/panel-route" ] || grep -qx 'use_exit=' "$DIR/state" 2>/dev/null; then
  inbound_rules ""
  [ ! -f "$DIR/panel-route" ] || { panel_route_clear; rm -f "$DIR/panel-route" "$DIR/panel-addrs"; }
fi
set -e

# --- обрыв соединений, которые правила больше не разрешают ---
# Tailscale сверяется с правилами в начале соединения: снятый или истекший доступ
# закрывает новые, а открытая SSH-сессия живет дальше, пока ноды видят друг друга
# по другому правилу. Показываем панели, кто сейчас подключен к этой ноде из сети
# (адрес и порт, без содержимого), она отвечает номерами строк, на которые правил
# нет, и мы рвем эти сокеты. Список снимаем ДО запроса: соединение по только что
# выданному доступу в него не попадет и не пострадает. Панель выбирает только из
# нашего списка, своих адресов она сюда передать не может.
# Видим программы самой ноды. Контейнеры с опубликованным портом и машины в сети
# за нодой не видны: Tailscale подменяет для них адрес клиента своим.
set +e
# Разбор «адрес:порт» из вывода ss - общий для трех awk ниже.
SPLIT_END='function split_end(s) {
  port = s; sub(/^.*:/, "", port)
  host = substr(s, 1, length(s) - length(port) - 1)
  gsub(/\\[|\\]/, "", host); sub(/%.*\$/, "", host); sub(/^::ffff:/, "", host)
}'
cut_sessions() {
  command -v ss >/dev/null 2>&1 || return 0
  MESH_IPS=\$(\$TS_LIMIT tailscale ip 2>/dev/null | tr '\n' ' ')
  [ -n "\$MESH_IPS" ] || return 0
  # Оба конца каждого соединения между нашим адресом в сети и чужим.
  ss -Htn state established 2>/dev/null | awk -v own=" \$MESH_IPS " "\$SPLIT_END"'
    {
      n = 0
      for (i = 1; i <= NF && n < 2; i++) if (\$i ~ /:[0-9]+\$/) end[++n] = \$i
      if (n < 2) next
      split_end(end[1]); if (!index(own, " " host " ")) next
      split_end(end[2]); if (index(own, " " host " ")) next
      if (host !~ /^100\\./ && host !~ /^fd7a:115c:a1e0:/) next
      print end[1], end[2]
    }' > "\$TMPD/mesh"
  [ -s "\$TMPD/mesh" ] || return 0
  # Входящее - то, чей порт на этом адресе кто-то слушает. Порт самого
  # tailscaled (PeerAPI: DNS шлюза выхода) не считаем: он работает мимо правил.
  ss -Htlnp 2>/dev/null | awk -v own=" \$MESH_IPS " "\$SPLIT_END"'
    /"tailscaled"/ { next }
    {
      for (i = 1; i <= NF; i++) if (\$i ~ /:[0-9]+\$/) break
      if (i > NF) next
      split_end(\$i)
      if (host == "*" || host == "0.0.0.0" || host == "::" || index(own, " " host " ")) print port
    }' | sort -u > "\$TMPD/listen"
  [ -s "\$TMPD/listen" ] || return 0
  # Адрес клиента, наш порт, порт клиента, оба конца сокета. Порт клиента нужен
  # панели: программа может звонить наружу со своего же слушаемого порта.
  awk "\$SPLIT_END"'
    NR == FNR { listen[\$1] = 1; next }
    {
      split_end(\$1); if (!(port in listen)) next
      own_port = port; split_end(\$2)
      sub(/%[^:]*:/, ":", \$1); sub(/%[^:]*:/, ":", \$2)  # фильтр ss не знает %имя
      print host, own_port, port, \$1, \$2
    }' "\$TMPD/listen" "\$TMPD/mesh" > "\$TMPD/conns"
  [ -s "\$TMPD/conns" ] || return 0
  # Первая строка - кто мы: токен мог остаться от прежней ноды (клон машины,
  # новый ключ), и тогда панель судила бы наши соединения по чужим правилам.
  {
    echo "self \$MESH_IPS"
    # За раз отдаем не больше 2000. Когда их больше, каждый прогон начинаем с
    # другого места: иначе хвост списка панель не увидела бы никогда.
    cut -d' ' -f1-3 "\$TMPD/conns" | sort -u > "\$TMPD/all"
    ALL=\$(grep -c . "\$TMPD/all"); SKIP=0
    if [ "\$ALL" -gt 2000 ]; then
      SKIP=\$((\$(date +%s) / 60 * 2000 % ALL))
      echo "NodeRoost: соединений из сети \$ALL, за прогон проверяю 2000" >&2
    fi
    { tail -n +\$((SKIP + 1)) "\$TMPD/all"; head -n "\$SKIP" "\$TMPD/all"; } | head -n 2000
  } > "\$TMPD/ask"
  # Прежняя панель этой ручки не знает и ответит 404: тогда ничего не рвем.
  CODE=\$(agent_curl -sS --max-time 15 --max-filesize 65536 -X POST --data-binary @"\$TMPD/ask" \
    -o "\$TMPD/cut" -w '%{http_code}' "\$API/sessions" 2>/dev/null) || return 0
  [ "\$CODE" = 200 ] && [ -s "\$TMPD/cut" ] || return 0
  awk '
    FNR == 1 { file++ }
    file == 1 { if (\$0 ~ /^[0-9]+\$/) wanted[\$0] = 1; next }
    file == 2 { if (FNR in wanted) denied[\$0] = 1; next }
    ((\$1 " " \$2 " " \$3) in denied) { print \$4, \$5 }
  ' "\$TMPD/cut" "\$TMPD/ask" "\$TMPD/conns" > "\$TMPD/kill"
  [ -s "\$TMPD/kill" ] || return 0
  while read -r FROM TO; do ss -HKtn src "\$FROM" dst "\$TO" 2>/dev/null; done \
    < "\$TMPD/kill" > "\$TMPD/killed"
  echo "NodeRoost: оборвано соединений без доступа: \$(grep -c . "\$TMPD/killed") из \$(grep -c . "\$TMPD/kill")" >&2
}
# Сумеет ли нода обрывать: 1 - да, 0 - нет ss или ядро собрано без этой функции.
# Настройки ядра прочесть негде - считаем, что умеет.
can_cut() {
  ss -Htln >/dev/null 2>&1 || { echo 0; return; }
  for F in "/boot/config-\$(uname -r)" "/lib/modules/\$(uname -r)/config"; do
    [ -r "\$F" ] || continue
    grep -q '^CONFIG_INET_DIAG_DESTROY=y' "\$F" && echo 1 || echo 0
    return
  done
  echo 1
}
cut_sessions
set -e

# --- корень своей CA в системном хранилище ноды ---
# Чтобы имена внутри сети открывались без ругани на сертификат СРАЗУ, а не после
# похода по машинам с файлом. Ставим ровно один корень — тот, отпечаток которого
# панель назвала в состоянии; скачанное сверяем с ним. Пусто в состоянии = корня
# быть не должно, и если он лежит, мы его убираем: выключенная в панели галочка
# обязана убирать доверие, а не только переставать его обновлять.
# Блок вне сравнения состояния (строка ca= в него не входит): он и так делает
# что-то, только когда отпечаток разошёлся с тем, что лежит на ноде.
WANT_CA=\$(grep '^ca=' "\$TMP" | cut -d= -f2-)
case "\$WANT_CA" in *[!0-9a-f]*) WANT_CA="";; esac
CA_DST=""; CA_UPD=""
if [ -d /usr/local/share/ca-certificates ]; then
  CA_DST=/usr/local/share/ca-certificates/noderoost-ca.crt; CA_UPD=update-ca-certificates
elif [ -d /etc/pki/ca-trust/source/anchors ]; then
  CA_DST=/etc/pki/ca-trust/source/anchors/noderoost-ca.crt; CA_UPD="update-ca-trust extract"
elif [ -d /etc/pki/trust/anchors ]; then  # openSUSE
  CA_DST=/etc/pki/trust/anchors/noderoost-ca.crt; CA_UPD=update-ca-certificates
elif [ -d /etc/ca-certificates/trust-source/anchors ]; then  # Arch
  CA_DST=/etc/ca-certificates/trust-source/anchors/noderoost-ca.crt; CA_UPD="update-ca-trust extract"
fi
# Отметка «хранилище не обновлено» ставится до правки файла и снимается после
# успеха. Без нее сорвавшееся обновление (кончилось место, прогон убит) не
# повторялось: файл уже такой, как надо, а корень так и оставался в доверенных.
CA_WAIT="$DIR/ca-pending"
ca_store() {
  if \$CA_UPD >/dev/null 2>&1; then rm -f "\$CA_WAIT"; echo "NodeRoost: \$1" >&2
  else echo "NodeRoost: не удалось обновить хранилище корней (\$CA_UPD), повторю" >&2; fi
}
if [ -n "\$CA_DST" ] && command -v openssl >/dev/null 2>&1; then
  set +e
  # До релиза 22 отметки не было, а скрипт подключения ее не ставит: в первый прогон
  # обновляем хранилище сами, иначе прежний срыв так и остался бы.
  if [ ! -f "$DIR/ca-checked" ] && \$CA_UPD >/dev/null 2>&1; then touch "$DIR/ca-checked"; fi
  HAVE=""
  [ -f "\$CA_DST" ] && HAVE=\$(openssl x509 -in "\$CA_DST" -noout -fingerprint -sha256 2>/dev/null \\
    | tr -d ':' | cut -d= -f2 | tr 'A-Z' 'a-z')
  if [ -z "\$WANT_CA" ]; then
    if [ -f "\$CA_DST" ] || [ -f "\$CA_WAIT" ]; then
      touch "\$CA_WAIT" 2>/dev/null
      rm -f "\$CA_DST"
      ca_store "сертификат CA панели убран из доверенных"
    fi
  elif [ "\$WANT_CA" = "\$HAVE" ] && [ -f "\$CA_WAIT" ]; then
    ca_store "сертификат CA панели добавлен в доверенные (\$CA_DST)"
  elif [ "\$WANT_CA" != "\$HAVE" ]; then
    if agent_curl -fsS --max-time 30 --max-filesize 1048576 -o "\$TMPD/ca" "\$API/ca" 2>/dev/null; then
      GOT=\$(openssl x509 -in "\$TMPD/ca" -noout -fingerprint -sha256 2>/dev/null \\
        | tr -d ':' | cut -d= -f2 | tr 'A-Z' 'a-z')
      # Проверяем байты расширения, чтобы поддельные имена не могли
      # имитировать строки вывода openssl x509 -text.
      PUBLIC_TLDS="@@PUBLIC_TLDS@@"
      NC=0
      if openssl x509 -in "\$TMPD/ca" -outform DER -out "\$TMPD/ca.der" 2>/dev/null &&
         od -An -v -tu1 "\$TMPD/ca.der" | LC_ALL=C awk -v public="\$PUBLIC_TLDS" '
        { for (i = 1; i <= NF; i++) bytes[++count] = \$i }
        # Границы одного DER-элемента. Вход ограничен размером ответа curl.
        function item(at, limit,    size, n) {
          if (at + 2 > limit) exit 1
          tag = bytes[at++]
          size = bytes[at++]
          if (size >= 128) {
            n = size - 128
            if (n < 1 || n > 3 || at + n > limit) exit 1
            size = 0
            while (n--) size = size * 256 + bytes[at++]
          }
          start = at
          end = at + size
          if (end > limit) exit 1
        }
        function verify_constraints(at, limit,    group, group_end, subtree, subtree_end, name, j, zeros) {
          item(at, limit)
          if (tag != 48 || end != limit) exit 1
          for (at = start; at < limit; at = group_end) {
            item(at, limit)
            group = tag
            group_end = end
            if ((group != 160 && group != 161) || seen_group[group]++) exit 1
            for (subtree = start; subtree < group_end; subtree = subtree_end) {
              item(subtree, group_end)
              if (tag != 48) exit 1
              subtree_end = end
              item(start, subtree_end)
              if (end != subtree_end) exit 1
              if (tag == 130) {
                name = ""
                for (j = start; j < end; j++) name = name sprintf("%c", bytes[j])
                name = tolower(name)
                if (name !~ /^\\.?[a-z0-9-]+(\\.[a-z0-9-]+)*\$/) exit 1
                if (group == 160) {
                  scoped = 1
                  sub(/^.*\\./, "", name)
                  if (name in known) exit 1
                } else {
                  excluded[name] = 1
                }
              } else if (tag == 135 && group == 161) {
                zeros = 1
                for (j = start; j < end; j++) if (bytes[j]) zeros = 0
                if (zeros && end - start == 8) ipv4 = 1
                if (zeros && end - start == 32) ipv6 = 1
              } else {
                exit 1
              }
            }
          }
        }
        END {
          n = split(public, tld, " ")
          for (i = 1; i <= n; i++) known[tld[i]] = 1
          item(1, count + 1)
          if (tag != 48 || end != count + 1) exit 1
          item(start, end)
          if (tag != 48) exit 1
          tbs_end = end
          for (at = start; at < tbs_end; at = end) {
            item(at, tbs_end)
            if (tag == 163) break
          }
          if (tag != 163 || end != tbs_end) exit 1
          item(start, end)
          if (tag != 48 || end != tbs_end) exit 1
          for (at = start; at < tbs_end; at = ext_end) {
            item(at, tbs_end)
            if (tag != 48) exit 1
            ext_end = end
            item(start, ext_end)
            if (tag != 6) exit 1
            # OID 2.5.29.30 (nameConstraints).
            if (end - start != 3 || bytes[start] != 85 || bytes[start+1] != 29 || bytes[start+2] != 30) continue
            if (found++) exit 1
            item(end, ext_end)
            if (tag != 1 || end - start != 1 || bytes[start] != 255) exit 1
            item(end, ext_end)
            if (tag != 4 || end != ext_end) exit 1
            verify_constraints(start, end)
          }
          if (!found || !ipv4 || !ipv6) exit 1
          if (!scoped) for (name in known) if (!(name in excluded)) exit 1
        }
      ' && [ "\$(grep -c '^-----BEGIN CERTIFICATE-----\$' "\$TMPD/ca")" = 1 ]; then
        NC=1
      fi
      if [ "\$NC" != "1" ]; then
        echo "NodeRoost: сертификат CA не поставлен - корень не ограничен именами" >&2
        echo "  (ему можно было бы верить для посторонних сайтов, а не только" >&2
        echo "   для имён внутри сети)" >&2
        rm -f "\$TMPD/ca"
      elif [ -n "\$GOT" ] && [ "\$GOT" = "\$WANT_CA" ]; then
        # Устанавливаем только проверенный сертификат, в каноническом PEM.
        openssl x509 -in "\$TMPD/ca" -out "\$TMPD/verified-ca"
        # Не записалась отметка - нет места: файл тоже не трогаем, повторим позже.
        if touch "\$CA_WAIT" 2>/dev/null && install -m 644 "\$TMPD/verified-ca" "\$CA_DST"; then
          ca_store "сертификат CA панели добавлен в доверенные (\$CA_DST)"
        else
          echo "NodeRoost: сертификат CA не записан - проверьте место на диске" >&2
        fi
      else
        echo "NodeRoost: сертификат CA не поставлен — отпечаток скачанного не совпал" >&2
      fi
      rm -f "\$TMPD/ca"
    fi
  fi
  set -e
fi

# --- сертификаты имён внутри сети ---
# Ключ генерится ЗДЕСЬ и здесь остаётся: панель видит только CSR и подписанный
# сертификат. Файлы кладём в /etc/noderoost/certs; после смены дёргаем хук
# cert-hook.sh, если он есть, — что именно перезапускать, решает админ ноды, а не
# панель: присылать чужой машине команды на выполнение мы не хотим.
# Блок идёт ДО проверки изменений: строки cert= в состояние не входят (иначе
# панель считала бы ноду отставшей на каждый выпуск), поэтому гейтить по нему нельзя.
CERTS=\$(grep '^cert=' "\$TMP" || true)
if [ -n "\$CERTS" ]; then
  set +e
  if ! command -v openssl >/dev/null 2>&1; then
    echo "NodeRoost: для сертификатов нужен openssl — поставьте его на этой ноде" >&2
  else
    mkdir -p /etc/noderoost/certs && chmod 700 /etc/noderoost/certs
    # Сертификат ставим, только если он на НАШ ключ: открытый ключ из него
    # совпадает с открытой половиной ключа ноды. Иначе файл поверх рабочего
    # сертификата ронял бы сервис при следующей перезагрузке хуком.
    cert_fits_key() {
      CK=\$(openssl x509 -in "\$1" -noout -pubkey 2>/dev/null) || return 1
      KK=\$(openssl pkey -in "\$2" -pubout 2>/dev/null) || return 1
      [ -n "\$CK" ] && [ "\$CK" = "\$KK" ]
    }
    # Сначала рядом, потом переименованием: файл из /tmp приезжал с чужой меткой
    # SELinux, и веб-сервер не мог его прочесть, а обрыв оставлял полсертификата.
    put_cert() {
      if install -m 644 "\$TMPD/crt" "\$CRT.new" && mv -f "\$CRT.new" "\$CRT"; then
        CHANGED=1; CHANGED_NAMES="\$CHANGED_NAMES \$NAME"
      else
        rm -f "\$CRT.new"
        echo "NodeRoost: сертификат для \$NAME не записан - проверьте место на диске" >&2
      fi
    }
    CHANGED=0
    CHANGED_NAMES=""  # какие именно имена сменились — уходит в хук аргументами
    printf '%s\n' "\$CERTS" > "\$TMPD/certs"
    # именно перенаправлением, а не «echo | while»: в dash пайп — это подшелл,
    # и выставленный внутри CHANGED наружу не вернулся бы
    while IFS= read -r LINE; do
      SPEC=\${LINE#cert=}
      NAME=\${SPEC%%|*}; REST=\${SPEC#*|}; FP=\${REST%%|*}; NEED=\${REST##*|}
      # Имя приходит от панели, а ей мы доверяем ровно настолько, насколько
      # обязаны. Без проверки «имя» вида ../../ssl/certs/ca-certificates заставило
      # бы агента под root переписать системное хранилище корней — то есть отдать
      # машину целиком. Пускаем только то, что бывает DNS-именем.
      # Ведущий «-» тоже отсекаем: имя уходит в cert-hook.sh аргументом и
      # выглядело бы для него опцией.
      case "\$NAME" in
        ''|.*|-*|*..*|*[!a-z0-9.-]*)
          echo "NodeRoost: имя сертификата отвергнуто: \$NAME" >&2
          continue;;
      esac
      KEY=/etc/noderoost/certs/\$NAME.key
      CRT=/etc/noderoost/certs/\$NAME.crt
      LOCAL=""
      [ -f "\$CRT" ] && LOCAL=\$(openssl x509 -in "\$CRT" -noout -fingerprint -sha256 2>/dev/null \
        | tr -d ':' | cut -d= -f2 | tr 'A-Z' 'a-z' | cut -c1-12)
      NEW_CSR=0
      if [ "\$NEED" = "1" ] || [ ! -s "\$KEY" ] || [ ! -f "\$CRT" ]; then
        NEW_CSR=1
      elif [ -n "\$FP" ] && [ "\$FP" != "\$LOCAL" ]; then
        CODE=\$(agent_curl -sS --max-time 30 --max-filesize 262144 -o "\$TMPD/crt" -w '%{http_code}' \
          "\$API/cert?name=\$NAME" 2>/dev/null || echo 000)
        if [ "\$CODE" = 200 ] && cert_fits_key "\$TMPD/crt" "\$KEY"; then
          put_cert
        elif [ "\$CODE" = 200 ]; then
          # Выданный панелью сертификат - на другой ключ (ключ на ноде заменили
          # или потеряли). Ставить его нельзя: с ключом ноды сервис не поднимется.
          echo "NodeRoost: сертификат для \$NAME выписан не на ключ этой ноды - запрашиваю новый" >&2
          NEW_CSR=1
        fi
        rm -f "\$TMPD/crt"
      fi
      if [ "\$NEW_CSR" = 1 ]; then
        # Пустой ключ (кончилось место) - не ключ: с ним сертификат не выпустить никогда.
        [ -s "\$KEY" ] || { openssl ecparam -genkey -name prime256v1 -out "\$KEY.new" 2>/dev/null \
          && chmod 600 "\$KEY.new" && mv -f "\$KEY.new" "\$KEY"; } || rm -f "\$KEY.new"
        openssl req -new -key "\$KEY" -subj "/CN=\$NAME" -addext "subjectAltName=DNS:\$NAME" -out "\$TMPD/csr" 2>/dev/null
        CODE=\$(agent_curl -sS --max-time 120 --max-filesize 262144 -X POST --data-binary @"\$TMPD/csr" -o "\$TMPD/crt" \
          -w '%{http_code}' "\$API/csr?name=\$NAME" 2>/dev/null || echo 000)
        if [ "\$CODE" = 200 ] && cert_fits_key "\$TMPD/crt" "\$KEY"; then
          put_cert
        elif [ "\$CODE" = 200 ]; then
          echo "NodeRoost: сертификат для \$NAME не поставлен - выписан не на ключ этой ноды" >&2
        else
          echo "NodeRoost: сертификат для \$NAME не выдан (HTTP \$CODE) — причина в панели, раздел DNS" >&2
        fi
        rm -f "\$TMPD/csr" "\$TMPD/crt"
      fi
    done < "\$TMPD/certs"
    rm -f "\$TMPD/certs"
    # Хук получает имена, у которых сертификат сменился: перезагружать весь
    # набор сервисов из-за одного продлённого имени — лишняя работа и лишний риск.
    [ "\$CHANGED" = 1 ] && [ -x "$DIR/cert-hook.sh" ] && "$DIR/cert-hook.sh" \$CHANGED_NAMES 9>&-
  fi
  set -e
fi
@@FORWARDING_IN_USE@@
# Значения форвардинга, которые были до панели. Нет записи (файл ставил скрипт
# подключения или прежний агент) - не трогаем ничего: лишнее включение уйдет с
# перезагрузкой, а выключение на хосте с контейнерами обрывает их сеть сразу.
restore_forwarding() {
  if [ -f "$DIR/forward.prev" ] && read -r V4 V6 < "$DIR/forward.prev"; then
    # Он мог понадобиться другим уже после записи - тогда не выключаем.
    if forwarding_in_use; then V4=; V6=; fi
    case "\$V4" in 0|1) sysctl -w net.ipv4.ip_forward="\$V4" >/dev/null 2>&1 || true ;; esac
    case "\$V6" in 0|1) sysctl -w net.ipv6.conf.all.forwarding="\$V6" >/dev/null 2>&1 || true ;; esac
  fi
  rm -f "$DIR/forward.prev"
}
# Состояние без строк cert=: только оно сравнивается, сохраняется и хешируется.
grep -v -e '^cert=' -e '^script=' -e '^update=' -e '^ca=' "\$TMP" > "\$TMPD/core" || true

# Подтверждаем ПРИМЕНЕНИЕ, а не факт запроса: панель иначе не отличает работающего
# агента от ноды, которая просто дёргает свой URL и ничего не делает. Шлём хеш
# применённого состояния — по нему видно и то, что нода отстала от задания.
# Дошедший отчет запоминаем: потерянный (панель перезапускалась) уходит снова со
# следующим опросом, иначе панель считала бы ноду отставшей до новой правки.
report() {
  HASH=\$(sha256sum "$DIR/state" 2>/dev/null | cut -d' ' -f1)
  CUTS=\$(can_cut)
  SENT="\$HASH \$SCRIPT_V \$AGENT_RELEASE \$CUTS"
  [ -n "\$HASH" ] && [ "\$SENT" != "\$(cat "$DIR/reported" 2>/dev/null)" ] || return 0
  if agent_curl -fsS --max-time 10 -X POST "\$API/applied?h=\$HASH&s=\$SCRIPT_V&r=\$AGENT_RELEASE&k=\$CUTS" >/dev/null 2>&1; then
    printf '%s\n' "\$SENT" > "$DIR/reported" || true
  fi
}
# То же о самом агенте, без хеша: задание может не встать никогда, а панель при
# этом считала бы, что на ноде прежний релиз, и предлагала бы обновить его снова.
report_release() {
  SENT="\$SCRIPT_V \$AGENT_RELEASE"
  [ "\$SENT" != "\$(cat "$DIR/reported-release" 2>/dev/null)" ] || return 0
  if agent_curl -fsS --max-time 10 -X POST "\$API/applied?h=&s=\$SCRIPT_V&r=\$AGENT_RELEASE&k=\$(can_cut)" >/dev/null 2>&1; then
    printf '%s\n' "\$SENT" > "$DIR/reported-release" || true
  fi
}

# tailscale set дёргаем ТОЛЬКО при изменении состояния, а состояние сохраняем лишь
# после успеха: сбойный set (напр. exit-нода ещё не видна в netmap) не «замораживает»
# повтор. connmark выше применяется каждый запуск независимо от этого.
# Сравнивает сам sh: cmp в урезанных образах RHEL нет.
if [ -f "$DIR/state" ] && [ "\$(cat "\$TMPD/core")" = "\$(cat "$DIR/state")" ]; then report; rm -f "\$TMP" "\$TMPD/core"; exit 0; fi
# Дальше настройки меняются по частям. Прервись прогон посередине, прежняя отметка
# врала бы: вернули в панели старое задание - и агент счел бы его уже примененным,
# оставив на ноде лишний маршрут.
rm -f "$DIR/state" "$DIR/reported"
report_release

# Форвардинг нужен любому узлу, раздающему маршруты (subnet-роутер) — без ip_forward
# пакеты молча дропаются. Закрепляем в sysctl.d, чтобы пережило ребут.
if [ "\$WANT_EXIT" = "true" ] || [ -n "\$ROUTES" ]; then
  # Что было до нас, запоминаем перед первой записью: на хосте с Docker или K8s
  # форвардинг включен и без панели, и выключать его, когда роль снята, нельзя.
  if [ ! -f /etc/sysctl.d/99-noderoost-exit.conf ] && [ ! -f "$DIR/forward.prev" ]; then
    printf '%s %s\n' "\$(sysctl -n net.ipv4.ip_forward 2>/dev/null)" \
      "\$(sysctl -n net.ipv6.conf.all.forwarding 2>/dev/null)" > "$DIR/forward.prev"
  fi
  # С включенным форвардингом ядро само забывает маршрут IPv6 по умолчанию,
  # полученный от роутера (RA), если не сказать accept_ra=2. Где RA разбирает
  # networkd или NetworkManager, стоит 0, и там не трогаем ничего. Прежние строки
  # файла сохраняем: в этот момент маршрута может и не быть. Нода, потерявшая его
  # раньше, узнается по адресу, который ядро само получило от роутера (mngtmpaddr).
  FWD=/etc/sysctl.d/99-noderoost-exit.conf
  for IF in \$({ ip -6 route show table main default 2>/dev/null | awk '/proto ra/ {for(i=1;i<NF;i++)if(\$i=="dev")print \$(i+1)}'
      ip -6 -o addr show scope global 2>/dev/null | awk '/ dynamic / && / mngtmpaddr/ {sub(/@.*/, "", \$2); print \$2}'; } | sort -u); do
    [ "\$(cat "/proc/sys/net/ipv6/conf/\$IF/accept_ra" 2>/dev/null)" = 1 ] || continue
    { echo 2 > "/proc/sys/net/ipv6/conf/\$IF/accept_ra"; } 2>/dev/null || true
    echo "net/ipv6/conf/\$IF/accept_ra = 2"
  done > "\$TMPD/ra"
  grep -s '/accept_ra = 2\$' "\$FWD" >> "\$TMPD/ra" || true
  { printf 'net.ipv4.ip_forward = 1\nnet.ipv6.conf.all.forwarding = 1\n'; sort -u "\$TMPD/ra"; } > "\$TMPD/fwd"
  mkdir -p /etc/sysctl.d
  cat "\$TMPD/fwd" > "\$FWD"
  sysctl -p /etc/sysctl.d/99-noderoost-exit.conf >/dev/null 2>&1 || true
elif [ -f /etc/sysctl.d/99-noderoost-exit.conf ]; then
  # Маршрутов и выхода больше нет - снимаем закрепление. Раньше файл оставался
  # навсегда: нода, переставшая быть роутером, продолжала маршрутизировать после
  # каждой перезагрузки, в том числе IPv6, которого в этой сети нет вовсе.
  # Рядом, при выключении, так же убираются корень панели и правила разметки.
  rm -f /etc/sysctl.d/99-noderoost-exit.conf
  restore_forwarding
fi
# Снимаем выход до роли шлюза: обе сразу Tailscale не держит и отказывал бы, а до
# снятия дело не дошло бы никогда.
if [ -z "\$USE_EXIT" ]; then
  \$TS_LIMIT tailscale set --exit-node=
  # Выход снят - правила для входящих и маршрут к панели больше не нужны.
  inbound_rules ""
  panel_route_clear; rm -f "$DIR/panel-route" "$DIR/panel-addrs"
fi
if [ "\$WANT_EXIT" = "true" ]; then
  \$TS_LIMIT tailscale set --advertise-routes="\$ROUTES" --advertise-exit-node
else
  \$TS_LIMIT tailscale set --advertise-routes="\$ROUTES" --advertise-exit-node=false
fi
if [ -n "\$USE_EXIT" ]; then
  # firewalld проверяет обратный путь для IPv6 сам, и строго: входящие он выбросит.
  if [ -n "\$WAN6" ] && systemctl is-active --quiet firewalld 2>/dev/null \
    && grep -qsE '^IPv6_rpfilter=(yes|true|strict)' /etc/firewalld/firewalld.conf; then
    echo "NodeRoost: firewalld не пустит входящие по IPv6, пока весь трафик идет через шлюз. Поставьте IPv6_rpfilter=loose в /etc/firewalld/firewalld.conf и перезапустите firewalld." >&2
    [ -n "\$WAN" ] || INBOUND_BAD=fw
  fi
  if [ -n "\$INBOUND_BAD" ]; then
    echo "NodeRoost: не встали правила для входящих соединений, с выходом через шлюз сервер не отвечает по внешнему адресу. Не включаю его; если он уже был включен, он остался." >&2
    if [ "\$INBOUND_BAD" = rp ]; then
      echo "NodeRoost: не удалось ослабить rp_filter на \$WAN: sysctl -w net.ipv4.conf.\$WAN.rp_filter=2" >&2
    elif [ "\$INBOUND_BAD" = fw ]; then :
    elif command -v iptables >/dev/null 2>&1; then
      echo "NodeRoost: если iptables поставлен позже Tailscale, перезагрузите сервер - агент повторит сам." >&2
    else
      echo "NodeRoost: на этой машине нет iptables - поставьте его и перезагрузите сервер, агент повторит сам." >&2
    fi
    exit 1
  fi
  \$TS_LIMIT tailscale set --exit-node="\$USE_EXIT" --exit-node-allow-lan-access
fi
# DNS меша. Сервер со своим резолвером, забравший весь DNS в меш, перестаёт
# видеть внутренние имена и делает это молча, поэтому настройку держит панель, а
# не человек на ноде: выставленное руками стирается первым же переподключением
# (скрипт зовёт tailscale up --reset).
if [ -n "\$MESH_DNS" ]; then
  \$TS_LIMIT tailscale set --accept-dns="\$MESH_DNS"
fi
mv "\$TMPD/core" "$DIR/state"   # успех — фиксируем состояние (при сбое сюда не дойдём → повтор)
rm -f "\$TMP"
report
EOF
chmod 700 "$DIR/apply.sh.new"
# На диск до подмены: на XFS обрыв питания в первые секунды оставлял файл пустым.
sync "$DIR/apply.sh.new" 2>/dev/null || true
mv -f "$DIR/apply.sh.new" "$DIR/apply.sh"

cat > /etc/systemd/system/noderoost-agent.service <<EOF
[Unit]
Description=NodeRoost agent (apply routes from panel)
# Только порядок, без Wants: с Wants systemd ПОДНИМАЛ tailscaled каждый раз,
# когда срабатывал таймер агента. Админ останавливал VPN на своей машине — и
# через минуту он оказывался запущен снова, без объяснений. Панель распоряжается
# настройками сети, а не питанием демона на чужом сервере.
After=tailscaled.service network-online.target
[Service]
Type=oneshot
# У oneshot таймаута запуска по умолчанию нет: зависший прогон (tailscale,
# сеть) висел вечно, а таймер, считающий от конца прогона, больше не срабатывал.
TimeoutStartSec=5min
# Свой /tmp: общий каталог на ноде читает любой пользователь, а агент пишет
# туда состояние, запрос сертификата и сам сертификат.
PrivateTmp=yes
# Через sh, а не сам файл: на системах с SELinux запустить файл из /lib65
# systemd не дают, и агент после установки не работал ни разу.
ExecStart=/bin/sh $DIR/apply.sh
EOF
cat > /etc/systemd/system/noderoost-agent.timer <<EOF
[Unit]
Description=NodeRoost agent timer
[Timer]
OnBootSec=20
OnUnitActiveSec=60
# По умолчанию systemd сдвигает запуск до минуты: после перезагрузки сервер с
# выходом через шлюз столько же не отвечал снаружи.
AccuracySec=1s
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now noderoost-agent.timer
# Применяем сразу, не дожидаясь таймера, и заново, даже если состояние то же.
"$DIR/apply.sh" force

echo
echo "NodeRoost: проверяю…"
fail=0
ok() { echo "  [ ok ] $1"; }
bad() { echo "  [FAIL] $1" >&2; fail=1; }

systemctl is-active --quiet noderoost-agent.timer && ok "агент запущен (раз в минуту)" \
  || bad "таймер агента не активен (systemctl status noderoost-agent.timer)"
# Запускаем сам юнит: таймер бывает активен и тогда, когда systemd не может
# запустить агента. При самообновлении юнит уже идет и ждал бы сам себя.
if [ "$(systemctl is-active noderoost-agent.service 2>/dev/null)" != activating ]; then
  systemctl start noderoost-agent.service \
    || bad "systemd не запускает агента (systemctl status noderoost-agent.service)"
fi
printf 'header = "X-NodeRoost-Agent: %s"\n' "$AGENT_TOKEN" \
  | curl -K - -fsS --max-time 15 "$API_URL" >/dev/null 2>&1 \
  && ok "панель отвечает, состояние забирается" \
  || bad "не достучаться до панели: $API_URL (DNS/сеть/токен)"
[ -f "$DIR/state" ] && ok "состояние применено" || bad "состояние не получено"

echo
command -v openssl >/dev/null 2>&1 || {
  echo "NodeRoost: на машине нет openssl - без него агент не обновится из панели и не поставит" >&2
  echo "  сертификаты. Поставьте пакет openssl, остальное агент сделает сам." >&2
}
if [ "$fail" = 0 ]; then
  echo "NodeRoost: агент установлен. Маршруты и exit теперь настраиваются в панели."
else
  echo "NodeRoost: агент установлен НЕ полностью — см. [FAIL] выше." >&2
  exit 1
fi
"""
# Подписывается вместе со скриптом. Панель не может ослабить проверку CA.
# Список замороженный (agent_tlds.txt), а не текущий public_tlds.txt: корень
# запрещает те домены, что были в списке при его выпуске, и обновление списка
# не должно отрезать уже выданные корни от новых узлов.
with open(os.path.join(os.path.dirname(__file__), "data", "agent_tlds.txt"),
          encoding="utf-8") as _tlds:
    TEMPLATE = TEMPLATE.replace(
        "@@PUBLIC_TLDS@@", " ".join(line.strip().lower() for line in _tlds
                                    if line.strip() and not line.startswith("#"))
    )


# Следы агента на машине: правила для входящих, маршрут к панели, форвардинг и
# (отдельно) корень CA. Общий текст для удаления агента и для переезда машины на другую
# панель (enroll.py). Выполнять без set -e, выход через шлюз снять до этого.
CLEANUP = r"""# снять connmark-правила сохранения inbound (иначе повиснут после удаления агента)
MARK=0x1
while ip rule del fwmark $MARK/$MARK table main priority 5200 2>/dev/null; do :; done
while ip -6 rule del fwmark $MARK/$MARK table main priority 5200 2>/dev/null; do :; done
# Интерфейсы берем из самих правил (см. connmark_clear в apply.sh).
for T in iptables ip6tables; do
  command -v $T >/dev/null 2>&1 || continue
  for IF in $($T -t mangle -S PREROUTING 2>/dev/null | awk '/CONNMARK/ {for(i=1;i<NF;i++)if($i=="-i")print $(i+1)}' | sort -u); do
    while $T -t mangle -D PREROUTING -i "$IF" -m conntrack --ctstate NEW -j CONNMARK --set-mark $MARK/$MARK 2>/dev/null; do :; done
    while $T -t mangle -D PREROUTING ! -i "$IF" -m conntrack --ctstate ESTABLISHED,RELATED -j CONNMARK --restore-mark --nfmask $MARK --ctmask $MARK 2>/dev/null; do :; done
  done
  while $T -t mangle -D PREROUTING ! -i tailscale0 -m addrtype --dst-type LOCAL -m conntrack --ctstate NEW -j CONNMARK --set-mark $MARK/$MARK 2>/dev/null; do :; done
  while $T -t mangle -D OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j CONNMARK --restore-mark --nfmask $MARK --ctmask $MARK 2>/dev/null; do :; done
done
if [ -f /lib65/noderoost-agent/rp-filter ]; then
  while read -r IF V; do
    case "$V" in 0|1) { echo "$V" > "/proc/sys/net/ipv4/conf/$IF/rp_filter"; } 2>/dev/null ;; esac
  done < /lib65/noderoost-agent/rp-filter
fi
# и маршрут к панели мимо принудительного выхода (приоритет 5190, см. apply.sh)
while ip -4 rule del priority 5190 2>/dev/null; do :; done
while ip -6 rule del priority 5190 2>/dev/null; do :; done
# Закрепленный панелью форвардинг тоже снимаем, возвращая значения, которые были
# до нее (без записи о них текущие не трогаем - см. apply.sh).
@@FORWARDING_IN_USE@@
if [ -f /etc/sysctl.d/99-noderoost-exit.conf ]; then
  rm -f /etc/sysctl.d/99-noderoost-exit.conf
  if read -r V4 V6 < /lib65/noderoost-agent/forward.prev; then
    if forwarding_in_use; then V4=; V6=; fi
    case "$V4" in 0|1) sysctl -w net.ipv4.ip_forward="$V4" >/dev/null 2>&1 ;; esac
    case "$V6" in 0|1) sysctl -w net.ipv6.conf.all.forwarding="$V6" >/dev/null 2>&1 ;; esac
  fi 2>/dev/null
fi"""
CLEANUP_CA = r"""# Корень панели из доверенных убираем: оставленный корень означал бы, что машина
# по-прежнему доверяет всему, что эта панель подпишет.
CA_WAS=""
[ ! -f /lib65/noderoost-agent/ca-pending ] || CA_WAS=1
for d in /usr/local/share/ca-certificates /etc/pki/ca-trust/source/anchors \
  /etc/pki/trust/anchors /etc/ca-certificates/trust-source/anchors; do
  [ -f "$d/noderoost-ca.crt" ] && rm -f "$d/noderoost-ca.crt" && CA_WAS=1
done
# update-ca-certificates оставляет ссылки на удаленный файл
find /etc/ssl/certs -maxdepth 1 -type l -lname '*noderoost-ca.*' -exec rm -f {} + 2>/dev/null
if [ -n "$CA_WAS" ]; then
  if update-ca-certificates >/dev/null 2>&1 || update-ca-trust extract >/dev/null 2>&1; then
    echo "NodeRoost: сертификат CA панели убран из доверенных."
  else
    echo "NodeRoost: сертификат CA панели остался в доверенных - проверьте место на диске и выполните update-ca-certificates (или update-ca-trust extract)." >&2
  fi
fi"""


_REMOVE = r"""#!/bin/sh
# NodeRoost — снять агента (нода перестанет получать маршруты из панели).
set +e
@@ROOT@@systemctl disable --now noderoost-agent.timer 2>/dev/null
# Идущий прогон вернул бы правила, корень CA или самого агента уже после снятия.
# KILL, а не обычная остановка: агент до релиза 19 по TERM продолжал работу.
systemctl kill -s KILL noderoost-agent.service 2>/dev/null
systemctl stop noderoost-agent.service 2>/dev/null
# Принудительный выход снимаем первым: без правил ниже ответы на входящие
# ушли бы в шлюз, и вход на сервер по внешнему адресу закрылся бы.
if [ -f /lib65/noderoost-agent/panel-route ] \
   || grep -q '^use_exit=.' /lib65/noderoost-agent/state 2>/dev/null; then
  if command -v timeout >/dev/null 2>&1; then timeout 60 tailscale set --exit-node=
  else tailscale set --exit-node=; fi \
    && echo "NodeRoost: выход в интернет через шлюз снят." \
    || echo "NodeRoost: не удалось снять выход через шлюз. Снимите сами: tailscale set --exit-node=" >&2
fi
rm -f /etc/systemd/system/noderoost-agent.service /etc/systemd/system/noderoost-agent.timer
systemctl daemon-reload 2>/dev/null
systemctl reset-failed noderoost-agent.service 2>/dev/null
@@CLEANUP@@
rm -rf /lib65/noderoost-agent
@@TELL@@echo "NodeRoost: агент снят."
echo "Маршруты и роль шлюза нода объявляет прежние; убрать: tailscale set --advertise-routes= --advertise-exit-node=false"
echo "Сертификаты сервисов в /etc/noderoost/certs оставлены — они ещё работают, пока не истекут."
"""

_TELL_REMOVED = r"""# Панель должна узнать, иначе через несколько минут пришлет алерт «агент молчит».
curl -fsS -m 15 -o /dev/null -X POST "@@STATE_URL@@/removed" 2>/dev/null \
  || echo "NodeRoost: панель не узнала о снятии и может прислать алерт, что агент молчит." >&2
"""


# Нужен ли форвардинг кому-то, кроме панели: контейнерам, виртуалкам (мост),
# WireGuard - или его включил файлом администратор. Общий текст для агента и для
# его удаления; без знаков доллара - в агенте он лежит внутри heredoc.
_FORWARDING_IN_USE = r"""forwarding_in_use() {
  [ -S /var/run/docker.sock ] || [ -S /run/containerd/containerd.sock ] \
  || ls -d /sys/class/net/*/bridge >/dev/null 2>&1 \
  || grep -qs '^DEVTYPE=wireguard' /sys/class/net/*/uevent \
  || grep -qsE '^[[:space:]]*-?net[./](ipv4[./]ip_forward|ipv[46][./]conf[./]all[./]forwarding)[[:space:]]*=[[:space:]]*1' \
    /etc/sysctl.conf /etc/sysctl.d/*.conf /run/sysctl.d/*.conf /usr/local/lib/sysctl.d/*.conf /usr/lib/sysctl.d/*.conf
}"""
TEMPLATE = TEMPLATE.replace("@@FORWARDING_IN_USE@@", _FORWARDING_IN_USE)
CLEANUP = CLEANUP.replace("@@FORWARDING_IN_USE@@", _FORWARDING_IN_USE)
_REMOVE = _REMOVE.replace("@@CLEANUP@@", CLEANUP + "\n" + CLEANUP_CA)

# С какого релиза агент обрывает соединения, на которые больше нет правил.
SESSIONS_RELEASE = 18

# Версия скрипта агента = хеш его текста. Меняем скрипт — меняется и она, и ноды
# со старой версией обновляются сами (см. блок самообновления внутри apply.sh).
SCRIPT_VERSION = hashlib.sha256(TEMPLATE.encode()).hexdigest()[:8]


def _dist(name: str) -> bytes:
    try:
        with open(os.path.join(DIST, name), "rb") as f:
            return f.read()
    except OSError:
        return b""


def manifest() -> dict:
    """Подписанный манифест релиза агента (release, script_sha256, released_at).

    Пусто — релиз не подписан: обновлять нечем, и панель об этом скажет прямо,
    вместо того чтобы предлагать кнопку, которая ничего не сделает.
    """
    raw = _dist("manifest.json")
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def manifest_signature() -> bytes:
    return _dist("manifest.sig")


def pubkey_b64() -> str:
    """Публичный ключ подписи одной строкой — вшивается в скрипт при установке."""
    pem = _dist("agent.pub")
    return base64.b64encode(pem).decode() if pem else ""


def release() -> int:
    return int(manifest().get("release", 0) or 0)


def signed_and_current() -> bool:
    """Подпись есть И она про ТОТ скрипт, который панель раздаёт сейчас.

    Иначе обновлять нельзя: нода сверит sha256 и откажется, а админ получит
    кнопку, которая молча не работает. Значит забыли выпустить релиз подписью.
    """
    return bool(manifest().get("script_sha256") == hashlib.sha256(TEMPLATE.encode()).hexdigest())


def whole(script: str) -> str:
    """Скрипт для «curl … | sh» одним блоком: sh разбирает его целиком и только
    потом выполняет. Без этого ответ, оборванный посреди строки
    «rm -rf /lib65/noderoost-agent», выполнялся как «rm -rf /lib».
    """
    head, _, body = script.partition("\n")
    return f"{head}\n{{\n{body.rstrip()}\n}}\n"


_ROOT_ONLY = """if [ "$(id -u)" != 0 ]; then
  echo "NodeRoost: нужны права root: выполните команду целиком, вместе с sudo в конце." >&2
  exit 1
fi
"""

# Без службы Tailscale агент ничего не применяет, и установка кончалась словами
# «состояние не получено». Условие то же, что в самом агенте.
_TAILSCALE_ON = """if command -v systemctl >/dev/null 2>&1 && ! systemctl is-active --quiet tailscaled 2>/dev/null; then
  echo "NodeRoost: служба Tailscale на этой машине не запущена, без нее агент не работает." >&2
  echo "  Агент не установлен. Запустите ее и повторите: systemctl enable --now tailscaled" >&2
  exit 1
fi
"""

# Команды агентов для нескольких серверов похожи: вставленная не в то окно ставила
# агента с чужими маршрутами и отчитывалась об успехе. Вне подписанного шаблона:
# это проверка места установки, а не часть агента.
_RIGHT_NODE = """HERE="$(tailscale ip 2>/dev/null || true)"
if [ -n "$HERE" ] && ! printf '%s\\n' "$HERE" | grep -qxF @@ADDRS@@; then
  echo "NodeRoost: эта команда - для ноды @@NODE@@ (@@SHOWN@@), а вы на машине с адресом" $HERE >&2
  echo "  Агент не установлен. Возьмите команду из карточки этой машины." >&2
  exit 1
fi
"""


def _right_node(name: str, addrs: list[str]) -> str:
    good = []
    for a in addrs:
        try:
            good.append(str(ipaddress.ip_address(a)))
        except ValueError:
            continue
    if not good:
        return ""
    # имя пришло из headscale, а скрипт идет под root
    name = re.sub(r"[^A-Za-z0-9.-]", "", name)
    return (
        _RIGHT_NODE.replace("@@ADDRS@@", " ".join(f"-e {a}" for a in good))
        .replace("@@NODE@@", name).replace("@@SHOWN@@", good[0])
    )


def build_setup(state_url: str, name: str = "", addrs: list[str] | None = None) -> str:
    # Ключ без номера релиза (манифест потерян или битый) не вшиваем: нода с
    # AGENT_RELEASE=0 приняла бы любой подписанный релиз выше нуля, то есть
    # захваченная панель могла бы откатить ее на самый старый. Без ключа нода
    # просто не обновляется, и установка об этом говорит.
    pub = pubkey_b64() if release() > 0 else ""
    script = (
        TEMPLATE.replace("@@STATE_URL@@", state_url)
        .replace("@@SCRIPT_V@@", SCRIPT_VERSION)
        .replace("@@PUBKEY@@", pub)
        .replace("@@RELEASE@@", str(release()))
    )
    if not pub:
        # Ключ вшивается ОДИН раз, при установке. Без него нода не примет ни
        # одного обновления - никогда, потому что проверять подпись будет
        # нечем. Молчать об этом нельзя: в панели кнопка обновления закрыта
        # отдельной проверкой, а установка выглядела полностью успешной.
        script += (
            '\necho "NodeRoost: ВНИМАНИЕ - в образе панели нет ключа подписи агента'
            ' или подписанного релиза." >&2\n'
            'echo "  Агент работает, но обновить его будет нечем: проверять подпись нечем." >&2\n'
            'echo "  Выпустите релиз агента с подписью и переустановите агента здесь." >&2\n'
        )
    head, _, body = script.partition("\n")
    return whole(f"{head}\n{_ROOT_ONLY}{_TAILSCALE_ON}{_right_node(name, addrs or [])}{body}")


def build_remove(state_url: str = "") -> str:
    # Без адреса - нода панели уже не известна (api/agent.py): сообщать некому.
    tell = _TELL_REMOVED.replace("@@STATE_URL@@", state_url) if state_url else ""
    return whole(_REMOVE.replace("@@TELL@@", tell).replace("@@ROOT@@", _ROOT_ONLY))


def extra_lines(
    wanted: list[tuple[str, str, bool]], update_release: int = 0, ca_fp: str = ""
) -> str:
    """Довесок к состоянию: версия скрипта агента, заказ обновления и сертификаты.

    В хешируемое состояние НЕ входит — иначе смена скрипта или выпуск сертификата
    показывали бы все ноды «отставшими», хотя маршруты у них ровно те, что нужно.

    `update=<релиз>` появляется, только когда обновление запросил АДМИНИСТРАТОР
    кнопкой в панели. Само по себе расхождение версий ноду не трогает: панель
    показывает, что агент устарел, а решение остаётся за человеком — и даже после
    его нажатия нода поставит только то, что подписано офлайн-ключом.

    `ca=<отпечаток>` — какой корень панели должен лежать у ноды в доверенных.
    Отпечаток, а не сам сертификат: состояние читается каждую минуту, и гонять в
    нём килобайт PEM незачем — по расхождению отпечатка нода сходит за файлом сама.
    """
    lines = f"script={SCRIPT_VERSION}\n"
    if update_release:
        lines += f"update={update_release}\n"
    if ca_fp:
        lines += f"ca={ca_fp}\n"
    return lines + cert_lines(wanted)


def cert_lines(wanted: list[tuple[str, str, bool]]) -> str:
    """Сертификаты для агента: `cert=<имя>|<отпечаток>|<нужен CSR>`.

    Намеренно НЕ входит в хешируемое состояние: выпуск идёт секунды, и пока он
    идёт, строка меняется дважды. Попади она в хеш — панель показывала бы «агент
    отстал» на каждый выпуск, хотя маршруты давно применены.
    """
    return "".join(
        f"cert={name}|{fp}|{'1' if need else '0'}\n" for name, fp, need in wanted
    )


def state_body(
    routes: list[str], want_exit: bool, use_exit: str = "", mesh_dns: str = ""
) -> str:
    """Желаемое состояние для агента. Порядок маршрутов стабилен — иначе агент
    считал бы перестановку изменением и дёргал tailscale set впустую.

    use_exit — тайнет-IP шлюза, через который форсировать ВЕСЬ трафик ноды
    (принудительный выход). Пусто = не форсим.

    mesh_dns — «true»/«false»: берёт ли нода DNS из меша. ПУСТО значит «панель не
    знает», и тогда агент настройку не трогает вовсе: нода могла быть подключена
    до появления этого выбора, и молча переключать ей резолвер — то же самое, от
    чего мы тут защищаемся."""
    return (
        f"routes={','.join(sorted(routes))}\n"
        f"exit={'true' if want_exit else 'false'}\n"
        f"use_exit={use_exit}\n"
        f"mesh_dns={mesh_dns}\n"
    )
