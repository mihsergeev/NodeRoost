#!/bin/sh
# Перезапускает контейнер headscale, когда панель просит применить изменения
# config.yaml (напр. DNS/MagicDNS). Запускается systemd path-юнитом
# noderoost-hs-apply.path при появлении флага. Живёт в /lib65 (бэкапится),
# НЕ в /usr (исключён из restic-бэкапа).
set -eu

# Каталог установки подставляет ops/install.sh. Этот скрипт лежит в /lib65, то
# есть вне каталога панели, и «от себя» путь не вычислить - получится /lib65.
# Ставите руками - поправьте строку, иначе флаг не найдётся и DNS в панели будет
# молча не применяться.
APP_DIR="${NODEROOST_APP:-/opt/noderoost}"
if [ ! -f "$APP_DIR/compose.yml" ]; then
    _near="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd || true)"
    if [ -n "${_near:-}" ] && [ -f "$_near/compose.yml" ]; then
        APP_DIR="$_near"
    else
        echo "hs-apply: не найден каталог установки ($APP_DIR) - поправьте APP_DIR" >&2
        exit 1
    fi
fi
FLAG="$APP_DIR/data/headscale/.restart-request"
IN_PROGRESS="$APP_DIR/data/headscale/.restart-in-progress"
STAMP="/run/noderoost-hs-apply.stamp"
MIN_GAP="${NODEROOST_HS_APPLY_GAP:-20}"
CONFIG="$APP_DIR/data/headscale/config/config.yaml"

LOCK=/run/noderoost-hs-apply.lock
( umask 077; : >> "$LOCK" )
chmod 600 "$LOCK"  # иначе замок мог занять любой пользователь
exec 9>>"$LOCK"
# Если restore держит замок, ждём: выход с оставшимся флагом немедленно
# вызвал бы сервис снова, пока systemd не отключит path-юнит по лимиту.
flock 9
[ -f "$FLAG" ] || [ -f "$IN_PROGRESS" ] || exit 0

# Systemd повторит обработку, пока есть запрос. Пауза ограничивает частоту
# попыток даже при невалидном конфиге или отказе Docker.
NOW=$(date +%s)
LAST=$(cat "$STAMP" 2>/dev/null || echo 0)
case "$LAST" in ''|*[!0-9]*) LAST=0 ;; esac
WAIT=$((MIN_GAP - NOW + LAST))
[ "$WAIT" -le "$MIN_GAP" ] || WAIT=$MIN_GAP  # часы перевели назад
[ "$WAIT" -le 0 ] || sleep "$WAIT"
date +%s > "$STAMP"

cd "$APP_DIR"
# Переименование забирает только текущий запрос. Правка, поступившая во время
# применения, создает новый флаг. Не удаляем ни один флаг при отказе.
if [ -f "$FLAG" ]; then
    mv -fT "$FLAG" "$IN_PROGRESS"
fi
# Конфиг и каталоги монтирования лежат там, куда пишет бэкенд. FIFO вместо
# конфига держал бы этот замок вечно (и с ним restore.sh), а подмененный
# симлинком каталог Docker смонтировал бы в headscale при перезапуске.
if [ ! -f "$CONFIG" ] || [ -L "$CONFIG" ]; then
    echo "hs-apply: $CONFIG - не обычный файл, перезапуск отменен" >&2
    rm -f "$IN_PROGRESS"
    exit 1
fi
# Симлинк, который создал не root, мог подложить только бэкенд (свои
# симлинки на другой диск админ делает от root - их не трогаем).
planted() { [ -L "$1" ] && [ "$(stat -c %u -- "$1")" != 0 ]; }
for d in "$APP_DIR/data/headscale" "$APP_DIR/data/headscale/config" \
         "$APP_DIR/data/headscale/lib" "$APP_DIR/data/headscale/run"; do
    if planted "$d"; then
        echo "hs-apply: $d - чужой симлинк, перезапуск отменен" >&2
        rm -f "$IN_PROGRESS"
        exit 1
    fi
done
REVISION=$(timeout 10 sha256sum "$CONFIG")
# Проверка конфига - с таймаутом. Файл, на который ссылается конфиг (имена
# внутри сети, политика), лежит там, куда пишет бэкенд: FIFO вместо него
# повесил бы configtest, а с ним и этот замок (restore.sh ждет его же).
# timeout убивает только клиент compose, сам контейнер остался бы висеть -
# поэтому имя задаем явно и удаляем контейнер сами.
CT_NAME="noderoost-hs-configtest-$$"
CT_RC=0
# stdin закрыт: timeout уводит команду в фон, и compose, читая терминал, вставал.
timeout -k 10 120 docker compose run -T --rm --no-deps --pull never --name "$CT_NAME" \
    headscale configtest </dev/null || CT_RC=$?
if [ "$CT_RC" != 0 ]; then
    docker rm -f "$CT_NAME" >/dev/null 2>&1 || true
    if [ "$CT_RC" = 124 ] || [ "$CT_RC" = 137 ]; then
        echo "hs-apply: проверка конфига headscale не уложилась в 120 с - перезапуск отменен" >&2
    fi
    exit "$CT_RC"
fi
[ "$REVISION" = "$(timeout 10 sha256sum "$CONFIG")" ] || exit 0

# docker compose сам подхватывает ./.env (COMPOSE_FILE=compose.yml:compose.caddy.yml)
docker compose restart headscale
for _ in $(seq 1 12); do
    if timeout 5 docker compose exec -T headscale headscale health >/dev/null 2>&1; then
        rm -f "$IN_PROGRESS"
        exit 0
    fi
    sleep 2
done
echo "hs-apply: headscale не прошел проверку после перезапуска" >&2
exit 1
