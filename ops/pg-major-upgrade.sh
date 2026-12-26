#!/bin/bash
# Переход базы панели на новый мажор Postgres (dump/restore), вызывается из
# ops/update.sh до правки .env и до `docker compose up -d`.
#
# Образ Postgres 18+ хранит кластер в data/postgres/<мажор>/docker, и контейнер
# нового мажора на каталоге со старым кластером не стартует («there appears to
# be PostgreSQL data in /var/lib/postgresql/18/docker»): простая смена образа
# оставляла панель без базы. pg_upgrade требует бинарники обоих мажоров в одном
# образе, поэтому переносим данные дампом:
#
#   1. останавливаем backend (единственный, кто пишет в базу), снимаем pg_dump -Fc
#      со старого сервера и считаем строки во всех таблицах;
#   2. старый сервер останавливаем, новый образ инициализирует кластер в
#      промежуточном data/postgres/.nr-upgrade-<новый>/docker, туда pg_restore;
#   3. сверяем число строк и ревизию схемы, останавливаем сервер штатно и одним
#      переименованием каталога делаем кластер рабочим: data/postgres/<новый>.
#
# Старый кластер data/postgres/<старый> не меняется: это путь назад (прежний код
# и образ поднимутся на нем как были) - удаляет его админ после проверки. Любой
# сбой до переименования убирает промежуточный каталог и запускает остановленные
# сервисы на старом образе: обновление останавливается, .env не тронут.
#
#   sudo ops/pg-major-upgrade.sh     (обычно запускает ops/update.sh)
#
# NODEROOST_PG_UPGRADE_RESULT=<файл> - записать туда старый и новый мажор (по строке),
# если переход выполнен: по ним update.sh возвращает прежнюю версию.
set -euo pipefail

cd "$(dirname "$0")/.."
APP="$(pwd)"
PGROOT="$APP/data/postgres"
MARKER=NODEROOST_UPGRADED_FROM

# Ловушка сигнала срабатывает и внутри команды с выводом в /dev/null: без этих
# копий причина прерывания пропадала.
exec 5>&1 6>&2
die() { echo "$*" >&2; exit 1; }

# Кластеры на диске: каталоги <мажор>/docker с PG_VERSION, равным имени.
OLD=""
for f in "$PGROOT"/*/docker/PG_VERSION; do
    [ -s "$f" ] || continue
    n="${f%/docker/PG_VERSION}"; n="${n##*/}"
    [[ "$n" =~ ^[0-9]+$ ]] || continue
    [ "$(tr -d ' \r\n' < "$f")" = "$n" ] || continue
    if [ -z "$OLD" ] || [ "$n" -gt "$OLD" ]; then OLD="$n"; fi
done
# Нет кластера - новая установка или база еще не создана: образ создаст ее сам.
[ -n "$OLD" ] || exit 0

# Мажор из собранного образа базы (Dockerfile мог поменять update.sh): из его
# окружения, без запуска контейнера в сети панели. Compose без config --images -
# через одноразовый контейнер.
NEW=""
IMG="$(docker compose config --images db </dev/null 2>/dev/null | tail -1 || true)"
if [ -n "$IMG" ]; then
    NEW="$(docker image inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$IMG" </dev/null 2>/dev/null \
           | sed -n 's/^PG_MAJOR=//p' | tail -1 || true)"
fi
if ! [[ "$NEW" =~ ^[0-9]+$ ]]; then
    NEW="$(docker compose run --rm --no-deps -T --entrypoint printenv db PG_MAJOR </dev/null 2>/dev/null \
           | tr -d '\r' | tail -1 || true)"
fi
[[ "$NEW" =~ ^[0-9]+$ ]] || die "не удалось узнать версию Postgres в образе базы (docker compose run db printenv PG_MAJOR)"

if [ "$NEW" -le "$OLD" ]; then
    if [ "$NEW" -lt "$OLD" ] && ! [ -s "$PGROOT/$NEW/docker/PG_VERSION" ]; then
        die "в data/postgres кластер Postgres $OLD, а образ базы - Postgres $NEW: он на этих данных не запустится."
    fi
    [ "$NEW" = "$OLD" ] || exit 0  # откат на прежний образ: его кластер на месте
    # Кластер уже перенесен. Если прежний кластер запускали после переноса
    # (откат на старую версию), его свежие данные в новом кластере не видны:
    # молча продолжать на новом значит потерять все, что записано после отката.
    if [ -f "$PGROOT/$NEW/$MARKER" ]; then
        FROM="$(sed -n 's/^from=//p' "$PGROOT/$NEW/$MARKER" | head -1)"
        if [[ "$FROM" =~ ^[0-9]+$ ]] && [ -s "$PGROOT/$FROM/docker/PG_VERSION" ]; then
            if [ "$PGROOT/$FROM/docker/postmaster.opts" -nt "$PGROOT/$NEW/$MARKER" ]; then
                echo "Кластер Postgres $FROM запускался после переноса базы на Postgres $NEW (откат на прежнюю версию?)," >&2
                echo "и записанного в нем после переноса в кластере $NEW нет. Обновление остановлено." >&2
                echo "Перенести базу заново из кластера $FROM:" >&2
                echo "  sudo mv $PGROOT/$NEW $PGROOT/$NEW.old-$(date -u +%Y%m%d) && sudo ops/update.sh" >&2
                echo "Оставить кластер $NEW: перенесите $PGROOT/$FROM за пределы data/postgres." >&2
                exit 1
            fi
            echo "   прежний кластер Postgres $FROM сохранен в $PGROOT/$FROM - удалите его, когда убедитесь," >&2
            echo "   что панель работает: sudo rm -rf $PGROOT/$FROM" >&2
        fi
    fi
    exit 0
fi

echo ">> база панели на Postgres $OLD, образ - Postgres $NEW: переношу данные (dump/restore)…"
STAGE="$PGROOT/.nr-upgrade-$NEW"
TARGET="$PGROOT/$NEW"
CT="noderoost-pg-upgrade-$(printf '%s' "$APP" | cksum | cut -d' ' -f1)"
PRE='PGPASSWORD="${POSTGRES_PASSWORD:-}"; export PGPASSWORD; U="${POSTGRES_USER:-noderoost}"; D="${POSTGRES_DB:-noderoost}"; '
old_sh() { docker compose exec -T db sh -c "$PRE$1"; }   # stdin передается
new_sh() { docker exec -i "$CT" sh -c "$PRE$1"; }
# Число строк в каждой таблице и ревизия схемы - по ним сверяем перенос.
COUNT_SQL="SELECT format('%I.%I=%s', table_schema, table_name,
  (xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I',
    table_schema, table_name), false, true, '')))[1]::text)
FROM information_schema.tables
WHERE table_type = 'BASE TABLE' AND table_schema NOT IN ('pg_catalog', 'information_schema')
ORDER BY 1;"
SUMMARY='exec psql -X -q -tA -v ON_ERROR_STOP=1 -U "$U" -d "$D"'
REV='psql -X -tA -U "$U" -d "$D" -c "select version_num from alembic_version" 2>/dev/null || true'

# Промежуточный каталог от прерванного прошлого запуска.
docker rm -f "$CT" >/dev/null 2>&1 || true
if [ -L "$STAGE" ]; then die "$STAGE - симлинк, обновление остановлено. Удалите его и запустите снова."; fi
rm -rf -- "$STAGE"
# Пустой data/postgres/<новый>/docker оставляет образ нового мажора, который
# пробовали запустить на старом кластере (git pull && docker compose up -d).
if [ -e "$TARGET" ]; then
    rmdir -- "$TARGET/docker" 2>/dev/null || true
    rmdir -- "$TARGET" 2>/dev/null \
        || die "$TARGET уже есть и не пуст, но кластера Postgres $NEW в нем нет. Перенесите его и запустите обновление снова."
fi

# Место: дамп и новый кластер рядом со старым, с запасом под WAL.
OLD_KB="$(du -sk -- "$PGROOT/$OLD" | cut -f1)"
FREE_KB="$(df -Pk -- "$PGROOT" | awk 'NR == 2 { print $4 }')"
NEED_KB=$((OLD_KB * 2 + 262144))
if [[ "$FREE_KB" =~ ^[0-9]+$ ]] && [ "$FREE_KB" -lt "$NEED_KB" ]; then
    die "Для переноса базы нужно ~$((NEED_KB / 1024)) МБ свободного места рядом с $PGROOT, свободно $((FREE_KB / 1024)) МБ. Освободите место и запустите обновление снова."
fi

RUNNING=$'\n'"$(docker compose ps --status running --services </dev/null 2>/dev/null || true)"$'\n'
WAS_DB=0; WAS_BACKEND=0
[[ "$RUNNING" == *$'\n'db$'\n'* ]] && WAS_DB=1
[[ "$RUNNING" == *$'\n'backend$'\n'* ]] && WAS_BACKEND=1

# Сбой до переименования: убираем промежуточный кластер и возвращаем сервисы
# в прежнее состояние. `start` запускает существующие контейнеры, то есть
# старый образ на старом кластере.
STARTED_DB=0
fail() {
    trap - ERR
    trap '' INT TERM HUP PIPE  # возврат сервисов доводим до конца
    exec >&5 2>&6
    set +e
    echo "$*" >&2
    if docker inspect "$CT" >/dev/null 2>&1; then
        docker logs --tail 20 "$CT" 2>&1 | sed 's/^/   /' >&2
        docker rm -f "$CT" >/dev/null 2>&1
    fi
    [ -L "$STAGE" ] || rm -rf -- "$STAGE"
    [ -z "${DUMP:-}" ] || rm -f -- "$DUMP.part"
    if [ "$WAS_DB" = 1 ] || [ "$WAS_BACKEND" = 1 ]; then
        # Не с первого раза: база на полном диске встает, когда место освободил
        # удаленный выше промежуточный кластер.
        for TRY in 1 2 3; do
            [ "$TRY" = 1 ] || sleep 5
            docker compose start db </dev/null >/dev/null 2>&1
            [ "$WAS_BACKEND" = 0 ] || docker compose start backend </dev/null >/dev/null 2>&1 || continue
            TRY=ok
            break
        done
        [ "$TRY" = ok ] || echo "Панель НЕ запустилась: проверьте свободное место и выполните: docker compose start db backend" >&2
    elif [ "$STARTED_DB" = 1 ]; then
        docker compose stop db </dev/null >/dev/null 2>&1
    fi
    echo "База осталась на Postgres $OLD ($PGROOT/$OLD), промежуточный кластер удален." >&2
    exit 1
}
trap 'fail "Перенос базы прерван: команда на строке $LINENO завершилась с ошибкой."' ERR
# Ctrl+C или обрыв SSH: ERR на них не срабатывает, и backend с базой оставались
# остановленными.
trap 'fail "Перенос базы прерван."' INT TERM HUP PIPE

# 1. Старый сервер: должен работать на старом образе.
if [ "$WAS_DB" = 0 ]; then
    docker compose start db </dev/null >/dev/null 2>&1 \
        || fail "Сервис db не запущен, а контейнера прежней версии нет - снять дамп с Postgres $OLD нечем."
    STARTED_DB=1
fi
deadline=$((SECONDS + 120))
until old_sh 'exec pg_isready -q -U "$U" -d "$D"' </dev/null >/dev/null 2>&1; do
    [ "$SECONDS" -lt "$deadline" ] || fail "Postgres $OLD не ответил за 2 минуты: docker compose logs db"
    sleep 2
done
RUN_MAJOR="$(old_sh 'printenv PG_MAJOR' </dev/null | tr -d '\r' || true)"
[ "$RUN_MAJOR" = "$OLD" ] || fail "Контейнер db работает на Postgres ${RUN_MAJOR:-?}, а не $OLD - перенос невозможен."

if [ "$WAS_BACKEND" = 1 ]; then
    echo "   останавливаю backend на время переноса"
    docker compose stop backend </dev/null
fi

DUMP_DIR="$APP/data/pre-update"
mkdir -m 700 "$DUMP_DIR" 2>/dev/null || true
if [ -L "$DUMP_DIR" ] || [ ! -d "$DUMP_DIR" ] || [ "$(stat -c %u -- "$DUMP_DIR")" != "$(id -u)" ]; then
    fail "$DUMP_DIR - не каталог root (симлинк или чужой каталог). Удалите его и запустите обновление снова."
fi
chmod 700 "$DUMP_DIR"
DUMP="$DUMP_DIR/noderoost-db-pg$OLD-to-pg$NEW-$(date -u +%Y%m%d-%H%M%S).dump"
echo "   дамп Postgres $OLD: $DUMP"
( umask 077; old_sh 'exec pg_dump -U "$U" -d "$D" -Fc' </dev/null > "$DUMP.part" ) \
    || fail "pg_dump не удался."
[ "$(head -c 5 "$DUMP.part")" = PGDMP ] || fail "pg_dump вернул не дамп."
mv -f -- "$DUMP.part" "$DUMP"
OLD_SUM="$(old_sh "$SUMMARY" <<< "$COUNT_SQL" | tr -d '\r')"
OLD_REV="$(old_sh "$REV" </dev/null | tr -d '\r')"
[ -n "$OLD_SUM" ] || fail "Не удалось посчитать строки в таблицах Postgres $OLD."
docker compose stop db </dev/null

# 2. Новый кластер в промежуточном каталоге. Свой PGDATA обходит проверку
# образа на старый кластер рядом; пользователь, пароль и имя базы - из
# окружения сервиса db, как при первой установке.
echo "   создаю кластер Postgres $NEW и загружаю дамп…"
docker compose run -d --no-deps --name "$CT" \
    -e "PGDATA=/var/lib/postgresql/.nr-upgrade-$NEW/docker" db </dev/null >/dev/null
# Во время initdb сервер слушает только сокет: готов тот, кто отвечает по TCP.
# Роль явно: без -U pg_isready ходит от root, и в логе базы остается FATAL.
deadline=$((SECONDS + 180))
until new_sh 'exec pg_isready -h 127.0.0.1 -q -U "$U" -d "$D"' </dev/null >/dev/null 2>&1; do
    [ "$(docker inspect -f '{{.State.Running}}' "$CT" 2>/dev/null)" = true ] \
        || fail "Postgres $NEW не запустился."
    [ "$SECONDS" -lt "$deadline" ] || fail "Postgres $NEW не ответил за 3 минуты."
    sleep 2
done
[ "$(new_sh 'printenv PG_MAJOR' </dev/null | tr -d '\r')" = "$NEW" ] || fail "Временный контейнер не на Postgres $NEW."
new_sh 'exec pg_restore -U "$U" -d "$D" --exit-on-error --no-password' < "$DUMP" \
    || fail "pg_restore в Postgres $NEW не удался."
new_sh 'exec vacuumdb -U "$U" -d "$D" --analyze-only --quiet' </dev/null \
    || echo "   ! ANALYZE после загрузки не прошел - статистику соберет autovacuum" >&2

# 3. Сверка и переключение.
NEW_SUM="$(new_sh "$SUMMARY" <<< "$COUNT_SQL" | tr -d '\r')"
NEW_REV="$(new_sh "$REV" </dev/null | tr -d '\r')"
if [ "$NEW_SUM" != "$OLD_SUM" ] || [ "$NEW_REV" != "$OLD_REV" ]; then
    diff <(printf '%s\nrevision=%s\n' "$OLD_SUM" "$OLD_REV") \
         <(printf '%s\nrevision=%s\n' "$NEW_SUM" "$NEW_REV") | sed 's/^/   /' >&2 || true
    fail "После загрузки в Postgres $NEW данные не совпали с Postgres $OLD (см. выше)."
fi
echo "   таблиц: $(printf '%s\n' "$NEW_SUM" | grep -c .), строки совпали${NEW_REV:+, ревизия схемы $NEW_REV}"
docker stop -t 120 "$CT" >/dev/null
[ "$(docker inspect -f '{{.State.ExitCode}}' "$CT")" = 0 ] || fail "Postgres $NEW остановился с ошибкой."
docker rm "$CT" >/dev/null
[ ! -e "$STAGE/docker/postmaster.pid" ] || fail "Postgres $NEW остановился не штатно (остался postmaster.pid)."
printf 'from=%s\nat=%s\ndump=%s\n' "$OLD" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$DUMP" > "$STAGE/$MARKER"
mv -- "$STAGE" "$TARGET"
trap - ERR INT TERM HUP PIPE

[ -z "${NODEROOST_PG_UPGRADE_RESULT:-}" ] || printf '%s\n' "$OLD" "$NEW" > "$NODEROOST_PG_UPGRADE_RESULT"
echo "   база перенесена на Postgres $NEW: $TARGET"
echo "   прежний кластер Postgres $OLD не тронут: $PGROOT/$OLD ($((OLD_KB / 1024)) МБ) - удалите его,"
echo "   когда убедитесь, что панель работает: sudo rm -rf $PGROOT/$OLD"
