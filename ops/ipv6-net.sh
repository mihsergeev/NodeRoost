#!/bin/bash
# IPv6 в сети контейнеров (compose.ipv6.yml), если Docker это умеет.
#
# Зачем - в шапке compose.ipv6.yml: без IPv6 в сети клиент, пришедший по IPv6,
# виден панели как адрес шлюза Docker (172.x.0.1). Скрипт вызывают
# ops/install.sh и ops/update.sh перед `docker compose up -d`. Руками тоже можно:
#
#   sudo ops/ipv6-net.sh
#
# Что делает:
#  - решает, нужен ли compose.ipv6.yml. NODEROOST_IPV6=0 в .env - нет. Сеть уже
#    с IPv6 - да. Иначе да, если Docker создает пробную сеть с IPv6 (Docker 27+
#    с рабочим ip6tables). Старый Docker, ядро без IPv6, цепочки ip6tables,
#    затертые фаерволом хоста, - пробная сеть не создается, остаемся на IPv4:
#    иначе `up -d` упал бы на создании сети, и панель не поднялась бы;
#  - дописывает или убирает compose.ipv6.yml в COMPOSE_FILE в .env;
#  - если сеть уже есть в другом режиме, пересоздает ее: удаляет контейнеры
#    сервисов панели и сеть, данные в ./data остаются, `up -d` вызывающего
#    скрипта поднимает все заново. Сам compose при смене enable_ipv6
#    останавливает контейнеры и пересоздает сеть, но запускает их со ссылкой
#    на удаленную сеть (проверено на Compose 5.8.1): backend не находит db,
#    frontend и caddy не стартуют. Если к сети подключены другие контейнеры,
#    ее не трогаем и только предупреждаем.
#
# --en - сообщения по-английски (для install.sh). Код выхода 0, кроме сбоя
# пересоздания сети (1) и запуска не из каталога установки (1).
set -euo pipefail

cd "$(dirname "$0")/.."
[ -f compose.yml ] && [ -f .env ] || { echo "Not a NodeRoost directory: $(pwd)" >&2; exit 1; }

EN=0
[ "${1:-}" = --en ] && EN=1
msg()  { if [ "$EN" = 1 ]; then printf '   %s\n' "$2"; else printf '   %s\n' "$1"; fi; }
warn() { if [ "$EN" = 1 ]; then printf '   ! %s\n' "$2" >&2; else printf '   ! %s\n' "$1" >&2; fi; }

OVR=compose.ipv6.yml
envval() { sed -n "s/^$1=//p" .env | tail -1 | tr -d "\r\"' "; }

CF="$(envval COMPOSE_FILE)"
# compose берет COMPOSE_FILE из окружения раньше, чем из .env: правка .env ничего
# бы не изменила, а сеть пересоздалась бы зря.
if [ -n "${COMPOSE_FILE:-}" ] && [ "$COMPOSE_FILE" != "$CF" ]; then
    msg "COMPOSE_FILE задан в окружении - сеть IPv6 не трогаю (подключите $OVR сами)" \
        "COMPOSE_FILE is set in the environment - leaving the IPv6 network alone (add $OVR yourself)"
    exit 0
fi
if [ -z "$CF" ]; then
    msg "в .env нет COMPOSE_FILE - сеть IPv6 не трогаю (см. $OVR)" \
        "no COMPOSE_FILE in .env - leaving the IPv6 network alone (see $OVR)"
    exit 0
fi
case ":$CF:" in *":$OVR:"*) HAVE=1 ;; *) HAVE=0 ;; esac

# Сеть internal этого проекта: по меткам compose, иначе по имени <проект>_internal.
PROJ="$(docker compose config 2>/dev/null </dev/null | sed -n 's/^name: *//p' | head -1 || true)"
[ -n "$PROJ" ] || PROJ="${COMPOSE_PROJECT_NAME:-$(envval COMPOSE_PROJECT_NAME)}"
[ -n "$PROJ" ] || PROJ="$(basename "$PWD" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9_-')"
NET="$(docker network ls --filter "label=com.docker.compose.project=$PROJ" \
    --filter label=com.docker.compose.network=internal --format '{{.Name}}' </dev/null 2>/dev/null | head -1 || true)"
if [ -z "$NET" ] && docker network inspect "${PROJ}_internal" >/dev/null 2>&1 </dev/null; then
    NET="${PROJ}_internal"
fi
CUR=""
[ -z "$NET" ] || CUR="$(docker network inspect -f '{{.EnableIPv6}}' "$NET" </dev/null 2>/dev/null || true)"

# Есть ли у хоста IPv6, по которому к нему могут прийти: от этого зависит, насколько
# громко предупреждать. Без команды ip считаем, что есть.
host_v6() {
    command -v ip >/dev/null 2>&1 || return 0
    ip -6 addr show scope global 2>/dev/null </dev/null | grep -q inet6
}

MODE="$(envval NODEROOST_IPV6 | tr 'A-Z' 'a-z')"
PROBE_ERR=""
WHY=""  # почему остаемся без IPv6: off, probe, foreign
case "$MODE" in
    0|false|no|off) WANT=0; WHY=off ;;
    *)
        if [ "$CUR" = true ]; then
            WANT=1
        else
            PROBE="noderoost-ipv6-probe-$$"
            if PROBE_ERR="$(docker network create --ipv6 "$PROBE" 2>&1 >/dev/null </dev/null)"; then
                docker network rm "$PROBE" >/dev/null 2>&1 </dev/null || true
                WANT=1
            else
                WANT=0
                WHY=probe
                PROBE_ERR="$(printf '%s' "$PROBE_ERR" | head -1 | cut -c1-200)"
            fi
        fi
        ;;
esac

# Пересоздаем сеть сами: удаляем контейнеры активных сервисов проекта
# (`up -d` создаст их заново) и саму сеть. Не `docker compose down`: он удаляет
# и контейнеры сервисов из неактивных профилей, которые `up -d` не вернет. Любой
# другой контейнер в сети (чужой проект, неактивный профиль, подключенный руками)
# не дал бы удалить сеть, а compose на `up` уронил бы панель - тогда режим не
# меняем и только предупреждаем.
RECREATE=0
MISMATCH=0
if [ "$WANT" = 1 ] && [ "$CUR" != true ]; then MISMATCH=1; fi
if [ "$WANT" = 0 ] && [ "$CUR" = true ]; then MISMATCH=1; fi
SERVICES=""
if [ -n "$NET" ] && [ "$MISMATCH" = 1 ]; then
    SERVICES=" $(docker compose config --services </dev/null 2>/dev/null | tr '\n' ' ' || true) "
    OURS=" "
    while read -r id svc; do
        case "$SERVICES" in *" $svc "*) OURS="$OURS$id " ;; esac
    done < <(docker ps -aq --no-trunc --filter "label=com.docker.compose.project=$PROJ" \
        --format '{{.ID}} {{.Label "com.docker.compose.service"}}' </dev/null 2>/dev/null || true)
    FOREIGN=""
    while read -r id name; do
        [ -n "$id" ] || continue
        case "$OURS" in *" $id "*) ;; *) FOREIGN="$FOREIGN $name" ;; esac
    done < <(docker network inspect -f '{{range $id, $c := .Containers}}{{$id}} {{$c.Name}}{{"\n"}}{{end}}' "$NET" </dev/null 2>/dev/null || true)
    if [ "$SERVICES" = "  " ]; then
        warn "docker compose config не ответил - режим IPv6 сети $NET не меняю." \
             "docker compose config failed - not changing the IPv6 mode of $NET."
        if [ "$CUR" = true ]; then WANT=1; else WANT=0; WHY=foreign; fi
    elif [ -n "$FOREIGN" ]; then
        warn "к сети $NET подключены контейнеры вне сервисов панели:$FOREIGN - режим IPv6 не меняю." \
             "containers outside the panel services are attached to $NET:$FOREIGN - not changing its IPv6 mode."
        warn "Отключите их (docker network disconnect) и запустите sudo ops/ipv6-net.sh или обновление снова." \
             "Disconnect them (docker network disconnect) and run sudo ops/ipv6-net.sh or the update again."
        if [ "$CUR" = true ]; then WANT=1; else WANT=0; WHY=foreign; fi
    else
        RECREATE=1
    fi
fi

if [ "$WANT" != "$HAVE" ]; then
    if [ "$WANT" = 1 ]; then
        NEWCF="$CF:$OVR"
    else
        NEWCF="$(printf '%s' ":$CF:" | sed "s|:$OVR:|:|g; s|^:||; s|:$||")"
    fi
    # Значение уходит в sed: только символы путей.
    if ! [[ "$NEWCF" =~ ^[A-Za-z0-9._/:-]+$ ]]; then
        warn "COMPOSE_FILE в .env с необычными символами - не правлю его, сеть IPv6 не трогаю." \
             "COMPOSE_FILE in .env has unusual characters - leaving it and the IPv6 network alone."
        exit 0
    fi
    sed -i "s|^COMPOSE_FILE=.*|COMPOSE_FILE=$NEWCF|" .env
fi

PRIVATE_RANGES=0
case " $(sed -n 's/^NODEROOST_ALLOW_IPS=//p' .env | tail -1 | tr -d "\r\"'" | tr ',\t' '  ') " in
    *" private_ranges "*) PRIVATE_RANGES=1 ;;
esac

if [ "$WANT" = 1 ] && [ "$CUR" != true ]; then
    msg "включаю IPv6 в сети контейнеров ($OVR): панель видит адрес клиента по IPv6" \
        "enabling IPv6 in the container network ($OVR): the panel sees IPv6 client addresses"
elif [ "$WANT" = 0 ] && host_v6; then
    case "$WHY" in
        probe)
            warn "Docker не создает сеть с IPv6: $PROBE_ERR" "Docker cannot create an IPv6 network: $PROBE_ERR"
            ;;
        off)
            warn "IPv6 в сети контейнеров выключен (NODEROOST_IPV6=$MODE в .env)." \
                 "IPv6 in the container network is off (NODEROOST_IPV6=$MODE in .env)."
            ;;
    esac
    warn "Клиенты по IPv6 будут видны панели с адресом шлюза Docker: для них не работают список" \
         "IPv6 clients will reach the panel as the Docker gateway address: the address list and"
    warn "NODEROOST_ALLOW_IPS и лимиты по адресу. Нужен Docker 27+ с ip6tables (docs/install.md, IPv6)." \
         "per-address limits do not work for them. Needs Docker 27+ with ip6tables (docs/install.md, IPv6)."
    if [ "$PRIVATE_RANGES" = 1 ]; then
        warn "В NODEROOST_ALLOW_IPS есть private_ranges: с ним панель открыта любому клиенту по IPv6." \
             "NODEROOST_ALLOW_IPS has private_ranges: with it the panel is open to any IPv6 client."
    fi
fi
# С IPv6 в сети контейнеров private_ranges тоже небезопасен, и предупреждаем
# всегда, а не по итогам пробы: при "ip6tables": false в daemon.json Docker сеть
# с IPv6 создает (проба проходит), но соединение по IPv6 по-прежнему принимает
# docker-proxy, и панель видит адрес шлюза - а он входит в private_ranges.
if [ "$WANT" = 1 ] && [ "$PRIVATE_RANGES" = 1 ]; then
    warn "В NODEROOST_ALLOW_IPS есть private_ranges. Если у Docker выключен ip6tables (\"ip6tables\": false" \
         "NODEROOST_ALLOW_IPS has private_ranges. If Docker runs with \"ip6tables\": false in"
    warn "в /etc/docker/daemon.json), клиент по IPv6 приходит с адреса шлюза Docker и проходит" \
         "/etc/docker/daemon.json, IPv6 clients arrive from the Docker gateway address and pass"
    warn "этот список. Перечислите вместо него свои сети, например 192.168.1.0/24." \
         "this list. List your own subnets instead, e.g. 192.168.1.0/24."
fi

if [ "$RECREATE" = 1 ]; then
    msg "пересоздаю сеть $NET: контейнеры панели удаляются, данные остаются, стек поднимется заново" \
        "recreating $NET: the panel containers are removed (data stays), the stack comes up again"
    # shellcheck disable=SC2086 # список сервисов - отдельные слова
    if ! docker compose rm -sf $SERVICES </dev/null || ! docker network rm "$NET" >/dev/null </dev/null; then
        warn "не удалось пересоздать сеть. Проверьте: docker compose ps; docker network inspect $NET" \
             "could not recreate the network. Check: docker compose ps; docker network inspect $NET"
        exit 1
    fi
fi
exit 0
