#!/bin/sh
# NodeRoost: восстановление из бэкап-архива (tar.gz, что делает панель).
# Кладёт файлы headscale (db.sqlite/config/ключи) на место, импортит panel.json
# в Postgres и перезапускает стек. У бэкенда нет доступа к Docker by design,
# поэтому оркестрация — здесь, на хосте.
#
#   sudo ops/restore.sh data/backups/noderoost-backup-YYYYMMDD-HHMMSS.tar.gz
#
# Второй аргумент — корень приложения (по умолчанию — каталог установки).
# Для DR на ПУСТОМ сервере сначала подними стек один раз (docker compose up -d),
# чтобы прогнать миграции, затем запусти restore.
#
# --force (в любом месте) - восстановить архив, снятый более новой версией
# панели, чем установленная (по умолчанию отказ, см. проверку версии ниже).
set -eu
umask 022  # см. ops/update.sh; секреты ниже пишутся со своим

FORCE=0
_n=$#
while [ "$_n" -gt 0 ]; do
    _a=$1
    shift
    _n=$((_n - 1))
    if [ "$_a" = --force ]; then FORCE=1; else set -- "$@" "$_a"; fi
done
unset _n _a

ARCHIVE="${1:?укажите путь к архиву бэкапа}"
# Корень установки. Скрипт, скопированный вне каталога панели (например, в
# /lib65/noderoost), вычислить путь «от себя» не может: получится /lib65. Тогда
# берется NODEROOST_APP или /opt/noderoost; если панель переехала, поправьте строку.
APP_ROOT="${NODEROOST_APP:-/opt/noderoost}"
# Запуск из ops/ каталога установки: берём этот каталог, даже если
# /opt/noderoost тоже есть. Там может лежать старая или другая установка, и
# восстановление ушло бы не в ту панель. Явный NODEROOST_APP важнее, если там
# есть установка.
_self="$(cd "$(dirname "$0")" 2>/dev/null && pwd || true)"
if [ "${_self##*/}" = ops ] && [ -f "${_self%/ops}/compose.yml" ] \
   && { [ -z "${NODEROOST_APP:-}" ] || [ ! -f "$APP_ROOT/compose.yml" ]; }; then
    APP_ROOT="${_self%/ops}"
fi
APP="${2:-$APP_ROOT}"
[ -f "$ARCHIVE" ] || { echo "нет архива: $ARCHIVE" >&2; exit 1; }
case "$ARCHIVE" in /*) ;; *) ARCHIVE="$(pwd)/$ARCHIVE" ;; esac
SELF="$_self/${0##*/}"
cd "$APP"
APP=$(pwd)

# Обновление и его откат меняют те же файлы и контейнеры (замок из ops/update.sh).
_sum=$(printf '%s' "$(pwd -P)" | cksum | cut -d' ' -f1)
LOCK="/run/noderoost-update-$_sum.lock"
RUN_LOG="/run/noderoost-restore-$_sum.log"
if [ -z "${NODEROOST_RESTORE_WORKER:-}" ] && command -v flock >/dev/null 2>&1 && ( umask 077; : >> "$LOCK" ) 2>/dev/null; then
    chmod 600 "$LOCK"
    exec 8>>"$LOCK"
    if ! flock -n 8; then
        echo "обновление или восстановление этой панели уже идет, дождитесь конца" >&2
        [ ! -f "$RUN_LOG" ] || echo "Ход последнего восстановления: $RUN_LOG" >&2
        exit 1
    fi
fi

# Дальше работает отдельный процесс в своей сессии с выводом в файл, а здесь этот
# файл только показываем (как в ops/update.sh). Обрыв SSH во время импорта возвращал
# старую базу headscale к уже новым настройкам панели, а на последнем шаге docker
# compose вставал на записи в терминал, которого нет, и замок оставался занят.
if [ -z "${NODEROOST_RESTORE_WORKER:-}" ] && [ -f "$SELF" ] && command -v setsid >/dev/null 2>&1 \
   && ( umask 077; rm -f "$RUN_LOG"; : > "$RUN_LOG" ) 2>/dev/null; then
    echo ">> восстановление не зависит от терминала: обрыв SSH его не прервет, ход - в $RUN_LOG"
    set -- "$ARCHIVE" "$APP"
    [ "$FORCE" = 0 ] || set -- --force "$@"
    NODEROOST_RESTORE_WORKER=1 setsid sh "$SELF" "$@" </dev/null >>"$RUN_LOG" 2>&1 &
    WORKER=$!
    GOT="" ASKED=""
    # Сигнал - только самому скрипту, не группе: команда, которая идет сейчас,
    # закончит сама, и откат не застанет ее на полпути.
    stop_worker() {
        GOT=1
        # Сначала сигнал: с «| tee» Ctrl+C убивает и tee, и вывод сообщения обрывал
        # этот процесс раньше, чем он останавливал восстановление.
        kill -TERM "$WORKER" 2>/dev/null || true
        [ -n "$ASKED" ] || echo ">> прерываю восстановление…" 2>/dev/null || true
        ASKED=$1
    }
    trap '' PIPE
    trap 'stop_worker INT' INT
    trap 'stop_worker TERM' TERM
    # tail из busybox не знает --pid: там останавливаем его сами
    TAIL_PID="--pid=$WORKER"
    tail "--pid=$$" -n 0 /dev/null >/dev/null 2>&1 || TAIL_PID=""
    # shellcheck disable=SC2086
    tail -n +1 -f $TAIL_PID "$RUN_LOG" 8>&- &
    TAIL=$!
    while :; do
        GOT=""
        RC=0
        wait "$WORKER" || RC=$?
        [ -n "$GOT" ] || break
    done
    trap '' INT TERM
    [ -n "$TAIL_PID" ] || { sleep 2; kill "$TAIL" 2>/dev/null || true; }
    wait "$TAIL" 2>/dev/null || true
    [ "$RC$ASKED" != 143INT ] || RC=130
    [ "$RC" != 0 ] || [ -z "$ASKED" ] || echo ">> прервать было уже нельзя: восстановление доведено до конца"
    exit "$RC"
fi

TMP=$(mktemp -d)
ENV_TMP=
STOPPED=0
REPLACED=0
HS_DATA="$APP/data/headscale"
# Прежние файлы headscale переименовываем тут же, а не копируем в сторону: возврат
# не требует места. Кончилось оно посреди восстановления - откат оставлял пустой
# ключ, и headscale больше не запускался.
OLD=.before-restore

# Перечень путей, которые заменяем. WAL/SHM у старой базы тоже нужны для отката.
headscale_files() {
    printf '%s\n' lib/db.sqlite lib/db.sqlite-wal lib/db.sqlite-shm \
        config/config.yaml config/extra-records.json
    for key in "$TMP"/headscale/lib/*.key; do
        [ ! -f "$key" ] || printf 'lib/%s\n' "${key##*/}"
    done
}

# Вывод compose - в файл, а не в терминал: после обрыва SSH запись в него
# останавливала compose, и восстановление висело с погашенной панелью.
quiet() {
    "$@" > "$TMP/compose.log" 2>&1 </dev/null && return 0
    cat "$TMP/compose.log" >&2
    return 1
}

cleanup() {
    rc=$?
    trap '' HUP INT TERM PIPE  # откат доводим до конца
    [ -z "$ENV_TMP" ] || rm -f -- "$ENV_TMP"
    if [ "$STOPPED" = 1 ]; then
        if [ "$REPLACED" != 0 ] && ! headscale_files | while IFS= read -r name; do
            if [ -e "$HS_DATA/$name$OLD" ] || [ -L "$HS_DATA/$name$OLD" ]; then
                mv -f "$HS_DATA/$name$OLD" "$HS_DATA/$name" || exit 1
            elif [ "$REPLACED" = 2 ]; then
                rm -f "$HS_DATA/$name" || exit 1  # такого файла до нас не было
            fi
        done; then
            echo "откат файлов не завершен, исходные файлы - рядом, с окончанием $OLD: $HS_DATA" >&2
            exit 1
        fi
        if ! quiet docker compose start headscale backend; then
            echo "не удалось снова запустить сервисы. Устраните причину и выполните: docker compose up -d" >&2
            exit 1
        fi
    fi
    rm -rf "$TMP"
    exit "$rc"
}
trap cleanup EXIT
# Терминала больше нет (или закрыт канал, если ssh без -t): без этой ловушки sh
# умирал, не запустив cleanup, и панель с headscale оставались остановленными.
hangup() {
    if ( umask 077; : >> /var/log/noderoost-restore.log ) 2>/dev/null; then
        exec >> /var/log/noderoost-restore.log 2>&1
    else
        exec > /dev/null 2>&1
    fi
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) соединение с терминалом потеряно, возвращаю как было"
    exit 129
}
catch_signals() {
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap hangup HUP PIPE
}
catch_signals
# Распаковываем ДО остановки контейнеров: битый файл не должен ронять живую
# панель. Своё сообщение — вместо «gzip: stdin: not in gzip format».
# Достаем только то, что скрипт использует дальше (и что кладет в архив
# backend/app/backup.py): архив пишет контейнер панели, а распаковывает root, и
# лишнее - тысячи файлов, огромные файлы, странные пути - не должно попадать на
# диск хоста вовсе. Имена берем из оглавления архива точным совпадением.
if ! tar -tzf "$ARCHIVE" > "$TMP/.list" 2>/dev/null; then
    echo "не читается как архив бэкапа: $ARCHIVE (повреждён или это не .tar.gz)" >&2
    exit 1
fi
grep -xE 'panel\.json|headscale/(db\.sqlite|config\.yaml|extra-records\.json)|headscale/lib/[A-Za-z0-9._-]+\.key' \
    "$TMP/.list" | sort -u > "$TMP/.members" || true
# Размеры нужных файлов - по оглавлению, до распаковки. Архив пишет контейнер
# панели, а разворачивает root во временный каталог (часто /tmp, бывает tmpfs в
# памяти): «ключ» или panel.json на десятки гигабайт забивал диск или память
# хоста раньше, чем скрипт доходил до проверок содержимого. Пределы с большим
# запасом над настоящими файлами; базу headscale большой сети можно пустить
# через NODEROOST_RESTORE_MAX_DB_MB.
# Владелец - числами: имя с пробелом в заголовке архива сдвигало бы колонки, и
# предел молча не применялся.
if ! tar --numeric-owner -tvzf "$ARCHIVE" > "$TMP/.vlist" 2>/dev/null; then
    echo "не читается как архив бэкапа: $ARCHIVE (повреждён или это не .tar.gz)" >&2
    exit 1
fi
_free_kb=$(df -Pk "$TMP" | awk 'NR == 2 { print $4 }')
if ! awk -v maxdb="${NODEROOST_RESTORE_MAX_DB_MB:-2048}" -v free_kb="${_free_kb:-0}" '
    BEGIN { mib = 1024 * 1024; total = 0; bad = 0 }
    {
        # GNU tar: права владелец размер дата время имя
        # Дата за пределами календаря печатается одним числом, и имя съезжает в $5:
        # файл проходил мимо предела. У настоящего бэкапа таких дат не бывает.
        if ($4 !~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]$/) {
            print "в архиве неверная дата файла: " $0 > "/dev/stderr"
            bad = 1
            next
        }
        name = $6; size = $3 + 0
        if (name == "panel.json") limit = 64 * mib
        else if (name == "headscale/db.sqlite") limit = maxdb * mib
        else if (name == "headscale/config.yaml") limit = mib
        else if (name == "headscale/extra-records.json") limit = 10 * mib
        else if (name ~ /^headscale\/lib\/[A-Za-z0-9._-]+\.key$/) limit = 16 * 1024
        else next
        total += size
        if (size > limit) {
            printf "в архиве слишком большой файл %s: %.0f байт (предел %.0f)\n", name, size, limit > "/dev/stderr"
            bad = 1
        }
    }
    END {
        if (bad) exit 1
        # запас 64 МБ: рядом еще копия текущих файлов headscale для отката
        if (total + 64 * mib > free_kb * 1024) {
            printf "мало места для распаковки: нужно %.0f байт, свободно %.0f\n", total + 64 * mib, free_kb * 1024 > "/dev/stderr"
            exit 1
        }
    }' "$TMP/.vlist"; then
    echo "восстановление остановлено до распаковки: $ARCHIVE" >&2
    exit 1
fi
rm -f "$TMP/.vlist"
unset _free_kb
if [ -s "$TMP/.members" ] \
   && ! tar -xzf "$ARCHIVE" --no-same-owner --no-recursion -C "$TMP" -T "$TMP/.members" 2>/dev/null; then
    echo "не читается как архив бэкапа: $ARCHIVE (повреждён или это не .tar.gz)" >&2
    exit 1
fi
rm -f "$TMP/.list" "$TMP/.members"

# Архив пишет контейнер панели, а разворачиваем мы его под root и копируем из
# него в каталоги, которые панель потом читает. Обычный cp идёт ПО симлинку в
# источнике: подложенный в архив симлинк на /root/.ssh/id_rsa или /etc/shadow
# скопировал бы содержимое этих файлов туда, откуда их видит контейнер.
# Поэтому: каждый нужный путь обязан быть обычным файлом, и копируем с -P.
check_plain() {
    if [ -L "$1" ] || { [ -e "$1" ] && [ ! -f "$1" ]; }; then
        echo "в архиве подменён путь (симлинк или не файл): ${1#$TMP/}" >&2
        exit 1
    fi
}
for dir in "$TMP/headscale" "$TMP/headscale/lib"; do
    [ ! -L "$dir" ] || { echo "в архиве каталог подменен симлинком: ${dir#$TMP/}" >&2; exit 1; }
done
check_plain "$TMP/panel.json"
check_plain "$TMP/headscale/db.sqlite"
check_plain "$TMP/headscale/config.yaml"
check_plain "$TMP/headscale/extra-records.json"
for _k in "$TMP"/headscale/lib/*.key; do check_plain "$_k"; done

# минимальная комплектность
[ -f "$TMP/panel.json" ] || { echo "в архиве нет panel.json" >&2; exit 1; }
[ -f "$TMP/headscale/db.sqlite" ] || { echo "в архиве нет headscale/db.sqlite" >&2; exit 1; }
# Проверяем страницы снимка до остановки сервисов, включая старые архивы.
# Без python3 (или без его модуля sqlite3) проверка ниже падала бы как на битой
# базе, и любой архив отклонялся как поврежденный. Говорим прямо.
if ! python3 -c 'import sqlite3' >/dev/null 2>&1; then
    echo "для проверки архива нужен python3 с модулем sqlite3 на хосте (apt-get install python3)" >&2
    exit 1
fi
if ! python3 - "$TMP/headscale/db.sqlite" <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

try:
    snapshot = Path(sys.argv[1])
    with snapshot.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\0":
            raise SystemExit(1)
    with closing(sqlite3.connect(f"{snapshot.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        valid = db.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
except (OSError, sqlite3.Error):
    valid = False
raise SystemExit(0 if valid else 1)
PY
then
    echo "db.sqlite в архиве повреждён" >&2
    exit 1
fi

# Архив от более новой версии панели: в нем настройки в форматах, которых
# установленная версия не знает, а база headscale могла пройти миграции его
# более нового релиза - старый headscale на ней не стартует. Отказываем, пока
# панель не обновлена до той же версии, или явно с --force.
ARCHIVE_VERSION=$(python3 - "$TMP/panel.json" <<'PY' 2>/dev/null || true
import json
import re
import sys

try:
    with open(sys.argv[1], "rb") as fh:
        version = json.load(fh).get("version", "")
except (OSError, ValueError, AttributeError):
    version = ""
print(version if isinstance(version, str) and re.fullmatch(r"[0-9A-Za-z._-]{1,64}", version) else "")
PY
)
PANEL_VERSION=$(sed -n 's/^NODEROOST_VERSION=//p' "$APP/.env" 2>/dev/null | tail -1 | tr -d "\r\"' ")
if [ -n "$ARCHIVE_VERSION" ] && [ -n "$PANEL_VERSION" ] && [ "$ARCHIVE_VERSION" != "$PANEL_VERSION" ] \
   && [ "$(printf '%s\n%s\n' "$PANEL_VERSION" "$ARCHIVE_VERSION" | sort -V | tail -1)" = "$ARCHIVE_VERSION" ]; then
    if [ "$FORCE" = 1 ]; then
        echo "   ! архив снят версией $ARCHIVE_VERSION, панель на $PANEL_VERSION - восстанавливаю (--force)" >&2
    else
        echo "архив снят более новой версией панели ($ARCHIVE_VERSION), установлена $PANEL_VERSION." >&2
        echo "Сначала обновите панель (sudo ops/update.sh) до $ARCHIVE_VERSION или новее," >&2
        echo "либо восстановите на свой риск: sudo ops/restore.sh --force $ARCHIVE" >&2
        exit 1
    fi
fi

# Дамп читается через stdin от имени пользователя backend. На общем томе
# не появляется файл с учетными данными, созданный от root.
docker compose run -T --rm --no-deps backend python -m app.restore_panel --check - < "$TMP/panel.json"

# Каталоги headscale лежат в data/, куда пишет бэкенд (uid 10001). Проверяем их
# до остановки сервисов: копия текущих файлов и mkdir ниже тоже не должны идти по
# подложенному симлинку. После mkdir проверка повторяется.
planted() { [ -L "$1" ] && [ "$(stat -c %u -- "$1")" != 0 ]; }
for d in "$APP/data" "$HS_DATA" "$HS_DATA/lib" "$HS_DATA/config"; do
    if planted "$d"; then
        echo "$d - чужой симлинк вместо каталога, восстановление остановлено" >&2
        exit 1
    fi
done

# Не даем хостовому помощнику перезапустить Headscale посреди восстановления.
# Ждем не вечно: помощник сам ограничен по времени (hs-apply.sh, юнит
# TimeoutStartSec), и замок, занятый дольше 5 минут, - уже сбой.
( umask 077; : >> /run/noderoost-hs-apply.lock )
exec 9>>/run/noderoost-hs-apply.lock
if ! flock -w 300 9; then
    echo "замок /run/noderoost-hs-apply.lock занят дольше 5 минут (применение конфига headscale?)." >&2
    echo "Посмотрите: systemctl status noderoost-hs-apply.service ; затем запустите восстановление снова" >&2
    exit 1
fi

mkdir -p "$HS_DATA/lib" "$HS_DATA/config"
_need_kb=$(du -sk "$TMP/headscale" | cut -f1)
_free_kb=$(df -Pk "$HS_DATA/lib" | awk 'NR == 2 { print $4 }')
if [ "${_free_kb:-0}" -lt "$((_need_kb + 16384))" ]; then
    echo "мало места на диске с $HS_DATA: нужно $((_need_kb / 1024 + 16)) МБ, свободно $((${_free_kb:-0} / 1024)) МБ. Ничего не изменено." >&2
    exit 1
fi
# Базу панели могли погасить перед восстановлением: импорт идет в нее.
if ! docker compose ps --status running --services </dev/null 2>/dev/null | grep -qx db; then
    echo ">> запускаю базу панели…"
    if ! quiet docker compose up -d --no-deps --wait db; then
        echo "база панели не запустилась, восстановление остановлено, ничего не изменено (docker compose logs db)" >&2
        exit 1
    fi
fi

HS_RAN=0
! docker compose ps --status running --services </dev/null 2>/dev/null | grep -qx headscale || HS_RAN=1
echo ">> останавливаю backend + headscale (db оставляю для импорта)…"
STOPPED=1
quiet docker compose stop backend headscale

echo ">> восстанавливаю файлы headscale…"
# Эти каталоги лежат в data/, куда пишет бэкенд (uid 10001): подмененный
# симлинком каталог направил бы запись root-а в любое место хоста.
# Симлинк, который создал не root, мог подложить только бэкенд (свои
# симлинки на другой диск админ делает от root - их не трогаем).
for d in "$APP/data" "$HS_DATA" "$HS_DATA/lib" "$HS_DATA/config"; do
    if planted "$d" || [ ! -d "$d" ]; then
        echo "$d - не каталог или чужой симлинк, восстановление остановлено" >&2
        exit 1
    fi
done
# Прошлое восстановление убили посреди переноса (kill -9, питание): прежние файлы
# лежат только здесь, возвращаем их на место.
if [ ! -e "$HS_DATA/lib/db.sqlite" ] && [ -e "$HS_DATA/lib/db.sqlite$OLD" ]; then
    headscale_files | while IFS= read -r name; do
        [ -e "$HS_DATA/$name" ] || [ ! -e "$HS_DATA/$name$OLD" ] || mv "$HS_DATA/$name$OLD" "$HS_DATA/$name" || exit 1
    done
elif [ -e "$HS_DATA/lib/db.sqlite$OLD" ]; then
    # Убили позже, до конца импорта: есть и прежняя база, и база из того архива.
    # Headscale так и стоит - прежняя возвращается, иначе при новом сбое откатываться
    # было бы не к чему. Headscale работает - нынешней базой уже пользуются. Вторую
    # не стираем: единственной копией может оказаться любая.
    KEEP="$HS_DATA/before-restore-$(date +%Y%m%d-%H%M%S)"
    mkdir -m 0700 "$KEEP" "$KEEP/lib" "$KEEP/config"
    trap '' HUP INT TERM PIPE
    headscale_files | while IFS= read -r name; do
        if [ "$HS_RAN" = 1 ]; then
            [ ! -e "$HS_DATA/$name$OLD" ] || mv "$HS_DATA/$name$OLD" "$KEEP/$name" || exit 1
        else
            [ ! -e "$HS_DATA/$name" ] || mv "$HS_DATA/$name" "$KEEP/$name" || exit 1
            [ ! -e "$HS_DATA/$name$OLD" ] || mv "$HS_DATA/$name$OLD" "$HS_DATA/$name" || exit 1
        fi
    done
    catch_signals
    if [ "$HS_RAN" = 1 ]; then
        echo "   прошлое восстановление оборвалось; база headscale, что была до него, сохранена в $KEEP"
    else
        echo "   прошлое восстановление оборвалось; вернул базу headscale, что была до него, файлы из того архива - в $KEEP"
    fi
    echo "   Когда эта копия станет не нужна, удалите каталог."
fi
# Остальные остатки не нужны: они старше нынешних файлов.
headscale_files | while IFS= read -r name; do rm -f "$HS_DATA/$name$OLD"; done
REPLACED=1
headscale_files | while IFS= read -r name; do
    [ ! -e "$HS_DATA/$name" ] || mv -f "$HS_DATA/$name" "$HS_DATA/$name$OLD" || exit 1
done
REPLACED=2  # прежние файлы все в стороне; до этого без копии лежит еще нетронутый
# Файлы создаем заново (install удаляет приемник), а не пишем поверх: cp
# открывает существующий приемник и идет по симлинку. Владельца ставит chown -h
# отдельно: install из uutils coreutils (Ubuntu 26.04) не принимает числовые
# -o/-g, а такого пользователя и группы на хосте обычно нет.
place_file() {  # режим владелец:группа источник приемник
    rm -f -- "$4"
    install -m "$1" "$3" "$4"
    chown -h "$2" "$4"
}
put_config() {
    place_file 0644 10001:10001 "$1" "$2"
}
# В tar права 0644. Снимок и ключи доступны только Headscale и группе панели
# (тот же gid 10001, что в data-owner.sh). Группа нужна для следующего бэкапа.
place_file 0640 0:10001 "$TMP/headscale/db.sqlite" "$HS_DATA/lib/db.sqlite"
if [ -f "$TMP/headscale/config.yaml" ]; then
    put_config "$TMP/headscale/config.yaml" "$HS_DATA/config/config.yaml"
fi
if [ -f "$TMP/headscale/extra-records.json" ]; then
    put_config "$TMP/headscale/extra-records.json" "$HS_DATA/config/extra-records.json"
fi
# С extra_records_path в конфиге headscale не стартует, если файла нет: архив мог
# быть снят до появления имён внутри сети, а конфиг в нём — уже с путём.
if grep -q '^ *extra_records_path:' "$APP/data/headscale/config/config.yaml" 2>/dev/null \
   && [ ! -f "$APP/data/headscale/config/extra-records.json" ]; then
    echo "   файла имён внутри сети нет — создаю пустой, иначе headscale не поднимется"
    printf '[]\n' > "$TMP/empty-records.json"
    put_config "$TMP/empty-records.json" "$HS_DATA/config/extra-records.json"
fi
for k in "$TMP"/headscale/lib/*.key; do
  if [ -f "$k" ]; then
      place_file 0640 0:10001 "$k" "$HS_DATA/lib/${k##*/}"
  fi
done
# Каталоги, созданные выше заново, и восстановленные файлы - в ту же схему
# владельцев, что после обновления: каталоги root с группой панели, файлы панели.
"$APP/ops/data-owner.sh" >/dev/null

echo ">> прогоняю миграции (на случай пустой БД) + импортирую panel.json в Postgres…"
# С таймаутом и явным именем: см. hs-apply.sh (FIFO в каталоге бэкенда). stdin
# закрыт: timeout уводит команду в фон, и compose, читая терминал, вставал намертво.
CT_NAME="noderoost-restore-configtest-$$"
if ! timeout -k 10 120 docker compose run -T --rm --no-deps --pull never --name "$CT_NAME" \
        headscale configtest </dev/null; then
    docker rm -f "$CT_NAME" >/dev/null 2>&1 || true
    echo "проверка восстановленного конфига headscale не прошла (или не уложилась в 120 с)" >&2
    exit 1
fi
docker compose run -T --rm --no-deps backend alembic upgrade head </dev/null
# Прервать импорт нельзя: контейнер доводит запись до конца и без нас, и откат файлов
# headscale оставил бы новые настройки панели со старой базой.
trap '' HUP INT TERM PIPE
docker compose run -T --rm --no-deps backend python -m app.restore_panel - < "$TMP/panel.json"
# После коммита panel.json оставляем восстановленную пару баз. При ошибке
# запуска cleanup повторит start, не возвращая только половину состояния.
REPLACED=0
headscale_files | while IFS= read -r name; do rm -f "$HS_DATA/$name$OLD"; done
# Ловушки не возвращаем: данные уже из архива, и прерывание здесь оставляло панель без
# рабочего ключа headscale, а выглядело отменой. Осталось немного, доводим до конца.

echo ">> поднимаю стек…"
docker compose up -d
STOPPED=0

# ── Ключ панели к восстановленному headscale ────────────────────────────────
# В архиве приехала БАЗА headscale, а вместе с ней и его список API-ключей.
# Ключ, которым ходит панель, лежит в .env — и если восстанавливаемся на другой
# машине, он там свой, новый: в восстановленной базе его нет, и панель молча
# показывает «headscale: down». Проверяем и, если ключ не подходит, выпускаем
# новый прямо здесь.
echo ">> проверяю ключ панели к headscale…"
probe_headscale_key() {
    # Проверяем настоящую авторизацию из backend, а не префикс в таблице CLI.
    # Возвращаем 42 только после явного отказа в авторизации. Ключ и ответ не печатаем.
    docker compose exec -T backend python - <<'PY'
import asyncio

from app.config import get_settings
from app.hs_client import HeadscaleClient, HeadscaleError


async def main():
    settings = get_settings()
    client = HeadscaleClient(settings.headscale_url, settings.headscale_api_key, timeout=3)
    for _ in range(12):
        try:
            await client.ping()
            return 0
        except HeadscaleError as exc:
            if exc.status_code in (401, 403):
                return 42
            await asyncio.sleep(2)
    return 1


raise SystemExit(asyncio.run(main()))
PY
}

KEY_STATUS=0
probe_headscale_key || KEY_STATUS=$?
if [ "$KEY_STATUS" = 42 ]; then
    NEW_KEY=$(docker compose exec -T headscale headscale apikeys create --expiration 3650d 2>/dev/null) \
        || { echo "   не удалось выпустить ключ панели" >&2; exit 1; }
    NEW_KEY=$(printf '%s' "$NEW_KEY" | tail -1 | tr -d '\r')
    case "$NEW_KEY" in
        ''|*[!a-zA-Z0-9._-]*) echo "   неожиданный формат нового ключа панели" >&2; exit 1 ;;
    esac
    ENV_TMP=$(mktemp "$APP/.env.restore.XXXXXX")
    if [ -f "$APP/.env" ]; then
        awk '!/^[[:space:]]*(export[[:space:]]+)?NODEROOST_HEADSCALE_API_KEY[[:space:]]*=/' \
            "$APP/.env" > "$ENV_TMP"
        chown --reference="$APP/.env" "$ENV_TMP"
    fi
    printf 'NODEROOST_HEADSCALE_API_KEY=%s\n' "$NEW_KEY" >> "$ENV_TMP"
    mv -fT -- "$ENV_TMP" "$APP/.env"
    ENV_TMP=
    unset NEW_KEY
    docker compose up -d --no-deps backend
    probe_headscale_key || { echo "   новый ключ не подтвердился в REST API headscale" >&2; exit 1; }
    echo "   новый ключ панели проверен через REST API headscale"
elif [ "$KEY_STATUS" != 0 ]; then
    echo "   не удалось проверить REST API headscale после восстановления" >&2
    exit 1
fi

if ! docker compose exec -T backend python - <<'PY'
import time
from urllib.error import URLError
from urllib.request import urlopen

for _ in range(20):
    try:
        with urlopen("http://127.0.0.1:8000/api/health", timeout=2):
            raise SystemExit(0)
    except (URLError, TimeoutError):
        time.sleep(2)
raise SystemExit(1)
PY
then
    echo "   backend не прошёл проверку после восстановления" >&2
    exit 1
fi

# Восстановленный config.yaml несёт имя и адрес ТОЙ машины, с которой снят архив.
# По имени приходят ноды, а по адресу (DERP) они связываются друг с другом, когда
# напрямую не выходит. Повторный запуск установщика чинит и то и другое.
env_val() { sed -n "s/^$1=//p" "$APP/.env" 2>/dev/null | tail -1 | tr -d "\r\"'"; }
CONF="$APP/data/headscale/config/config.yaml"
SRV="$(sed -n 's/^server_url: *//p' "$CONF" | head -1 | tr -d "\r\"' ")"
SRV="${SRV#*//}"
SRV="${SRV%/}"
HSD="$(env_val NODEROOST_HS_DOMAIN)"
IP="$(env_val NODEROOST_PANEL_IP)"
DERP="$(sed -n 's/^  *ipv[46]: *//p' "$CONF" | tr -d "\r\"' " | sed 's/#.*//')"
OTHER=""
if [ -n "$HSD" ] && [ -n "$SRV" ] && [ "$SRV" != "$HSD" ]; then
    OTHER=1
    echo
    echo "   ВНИМАНИЕ: архив снят с сервера $SRV, а этот обслуживает $HSD."
    echo "   Ноды помнят старое имя и придут на него: направьте его DNS-запись на этот сервер."
fi
if [ -n "$IP" ] && [ -n "$DERP" ] && ! printf '%s\n' "$DERP" | grep -qxF "$IP"; then
    OTHER=1
    echo
    echo "   ВНИМАНИЕ: ретранслятор (DERP) в архиве настроен на другой адрес: $(echo $DERP)."
    echo "   Ноды, которым не удается соединиться напрямую, останутся без связи."
fi
if [ -n "$OTHER" ]; then
    echo "   Чтобы этот сервер принимал старое имя и раздавал свой адрес, выполните:"
    echo "     sudo $APP/ops/install.sh --dir $APP --panel-domain $(env_val NODEROOST_DOMAIN) --hs-domain $HSD \\"
    echo "       --allow-ips \"$(env_val NODEROOST_ALLOW_IPS)\" --public-ip ${IP:-АДРЕС}"
    echo
fi

echo "   Вход - с паролем и 2FA той панели, с которой снят архив."
echo ">> ГОТОВО. Проверь: docker compose ps ; вход в панель ; docker compose exec headscale headscale nodes list"
