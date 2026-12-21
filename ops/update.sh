#!/bin/bash
# Обновление NodeRoost до свежего релиза.
#
# Просто `git pull && docker compose up -d` НЕ обновляет панель: теги образов
# берутся из NODEROOST_VERSION в .env, а .env — локальный файл, который git не
# трогает. Команды отрабатывают без единой ошибки, и панель остаётся на прежней
# сборке. Этот скрипт переносит версию из .env.example (её двигает релиз) в .env
# и поднимает стек.
#
#   sudo ops/update.sh
#
set -euo pipefail

cd "$(dirname "$0")/.."
APP="$(pwd)"
[ -f compose.yml ] && [ -f .env ] || { echo "Это не каталог установки NodeRoost: $APP"; exit 1; }
# Путь уходит в sed (помощники под root, systemd-юниты) и в пути юнитов: символы
# | & \ и перевод строки ломали замену, пробел - пути в юнитах systemd. Тот же
# допустимый набор, что у --dir в install.sh; проверяем до любых изменений.
if ! [[ "$APP" =~ ^/[A-Za-z0-9._/-]+$ ]] || [[ "$APP/" == */../* ]]; then
    echo "Путь установки должен состоять из букв, цифр и . _ - / : $APP" >&2
    echo "Перенесите панель в каталог вроде /opt/noderoost и запустите обновление оттуда." >&2
    exit 1
fi

# Локальные правки в рабочем дереве молча затирать нельзя — они могут быть
# осмысленными (свой Caddyfile, патч). Останавливаемся и говорим прямо.
if [ -e .git ] && ! git diff --quiet HEAD 2>/dev/null; then
    echo "В $APP есть незакоммиченные изменения — обновление остановлено."
    echo "Посмотрите 'git status', сохраните или отмените их и запустите снова."
    exit 1
fi

SELF_SUM="$(cksum < ops/update.sh)"
# Откуда обновляемся - для подсказки отката, если новая версия не поднимется.
# При перезапуске новой версией скрипта код уже обновлен: прежняя версия
# передает исходный коммит, а старые версии без этой передачи - нет, тогда он
# остался в reflog как HEAD@{1}.
PREV_REF="${NODEROOST_UPDATE_PREV:-}"
if [ -z "$PREV_REF" ] && [ -e .git ]; then
    if [ -n "${NODEROOST_UPDATE_REEXEC:-}" ]; then
        PREV_REF="$(git rev-parse -q --verify 'HEAD@{1}' 2>/dev/null || true)"
    else
        PREV_REF="$(git rev-parse -q --verify HEAD 2>/dev/null || true)"
    fi
fi
echo ">> забираю свежий код…"
if [ -e .git ]; then
    if git symbolic-ref -q HEAD >/dev/null; then
        git pull --ff-only
    else
        # The installer checks out a release tag, leaving HEAD detached.
        git fetch --tags origin
        TAG="$(git tag --sort=-version:refname | awk '/^v[0-9]+\.[0-9]+\.[0-9]+$/ && !found { print; found=1 }')"
        [ -n "$TAG" ] || { echo "Не найден тег стабильного релиза."; exit 1; }
        git merge --ff-only "refs/tags/$TAG"
    fi
fi

# bash уже читает этот файл, и после обновления кода процесс продолжил бы старую
# версию скрипта: исправления в самом update.sh вступали бы в силу только со
# следующего обновления. Если скрипт изменился, продолжаем его новой версией.
if [ -z "${NODEROOST_UPDATE_REEXEC:-}" ] && [ "$(cksum < ops/update.sh)" != "$SELF_SUM" ]; then
    echo ">> скрипт обновления изменился — продолжаю новой версией"
    NODEROOST_UPDATE_REEXEC=1 NODEROOST_UPDATE_PREV="$PREV_REF" exec bash ops/update.sh "$@"
fi

# Пропуск между caddy-docker-proxy и nginx фронта (compose.caddy.yml): без него
# compose в этом режиме не стартует. Создаем один раз до первого вызова compose,
# дальше значение не меняется. С compose.tls.yml он лежит в .env без дела.
if ! grep -q '^NODEROOST_EDGE_SECRET=..*' .env; then
    EDGE_SECRET="$(od -An -tx1 -N32 /dev/urandom | tr -d ' \n')"
    [ "${#EDGE_SECRET}" -eq 64 ] || { echo "не удалось создать NODEROOST_EDGE_SECRET"; exit 1; }
    if grep -q '^NODEROOST_EDGE_SECRET=' .env; then
        sed -i "s|^NODEROOST_EDGE_SECRET=.*|NODEROOST_EDGE_SECRET=$EDGE_SECRET|" .env
    else
        printf '\n# Пропуск от caddy-docker-proxy к фронту (compose.caddy.yml), создан ops/update.sh\nNODEROOST_EDGE_SECRET=%s\n' "$EDGE_SECRET" >> .env
    fi
    unset EDGE_SECRET
    echo ">> в .env добавлен NODEROOST_EDGE_SECRET (пропуск от caddy-docker-proxy)"
fi
# Секрет попадает в регулярку nginx фронта (map в frontend/nginx.conf): символ
# вроде . + * ( | ослабил бы проверку пропуска или не дал nginx стартовать.
# Значение, вписанное руками, проверяем до любых изменений.
EDGE_CHECK="$(sed -n 's/^NODEROOST_EDGE_SECRET=//p' .env | tail -1 | tr -d "\r\"' ")"
if [ -n "$EDGE_CHECK" ] && ! [[ "$EDGE_CHECK" =~ ^[A-Za-z0-9]{32,}$ ]]; then
    echo "NODEROOST_EDGE_SECRET в .env неверного формата: нужны только буквы и цифры, не короче 32." >&2
    echo "Удалите строку NODEROOST_EDGE_SECRET из $APP/.env и запустите обновление снова -" >&2
    echo "скрипт создаст новый секрет (или впишите результат: openssl rand -hex 32)." >&2
    exit 1
fi
unset EDGE_CHECK

# Пароль базы compose подставляет в строку подключения бэкенда как есть
# (NODEROOST_DB_URL в compose.yml): @ / # ? % и подобные ломают ее разбор, и
# бэкенд не подключается к базе. Только предупреждаем - пароль меняет админ,
# в .env и в самой базе (ALTER USER), обновление его не трогает.
DB_PASS_CHECK="$(sed -n 's/^NODEROOST_DB_PASSWORD=//p' .env | tail -1 | tr -d "\r\"'")"
if [ -n "$DB_PASS_CHECK" ] && ! [[ "$DB_PASS_CHECK" =~ ^[A-Za-z0-9._~-]+$ ]]; then
    echo "   ! в NODEROOST_DB_PASSWORD есть символы кроме букв, цифр и . _ ~ - :" >&2
    echo "     пароль попадает в строку подключения как есть, и бэкенд может не подключиться" >&2
    echo "     к базе. Смените его на буквы и цифры (openssl rand -hex 16) - в .env и в базе." >&2
fi
unset DB_PASS_CHECK

NEW="$(sed -n 's/^NODEROOST_VERSION=\(.*\)/\1/p' .env.example | head -1)"
CUR="$(sed -n 's/^NODEROOST_VERSION=\(.*\)/\1/p' .env | head -1)"
if [ -n "$NEW" ] && [ "$NEW" != "$CUR" ]; then
    # Prepare the target images before changing the saved release in .env.
    export NODEROOST_VERSION="$NEW"
    echo ">> версия: $CUR → $NEW"
else
    echo ">> версия та же ($CUR) — обновляю на месте"
fi

# Образ headscale, закрепленный в .env, обновление не трогает: оно переносит
# только NODEROOST_VERSION. Строка из старого .env.example (cp .env.example .env)
# навсегда оставляла установку на прежнем headscale. Только предупреждаем:
# менять версию headscale (его миграции назад не откатываются) решает админ.
HS_DEFAULT="$(sed -n 's/.*\${NODEROOST_HEADSCALE_IMAGE:-\([^}]*\)}.*/\1/p' compose.yml | head -1)"
HS_PIN="$(sed -n 's/^NODEROOST_HEADSCALE_IMAGE=//p' .env | tail -1 | tr -d "\r\"' ")"
if [ -n "$HS_PIN" ] && [ -n "$HS_DEFAULT" ] && [ "$HS_PIN" != "$HS_DEFAULT" ]; then
    case "$HS_PIN" in
        headscale/headscale:*|docker.io/headscale/headscale:*)
            echo "   ! в .env закреплен образ headscale: $HS_PIN" >&2
            echo "     релиз ставит: $HS_DEFAULT" >&2
            echo "     Чтобы брать headscale из релиза, удалите строку NODEROOST_HEADSCALE_IMAGE" >&2
            echo "     из $APP/.env (или впишите новое значение) и запустите обновление снова." >&2
            ;;
        *)
            # Свой образ (local/... из deploy/headscale) ставят сознательно.
            echo "   headscale из своего образа ($HS_PIN), в релизе: $HS_DEFAULT"
            ;;
    esac
fi
unset HS_DEFAULT HS_PIN

# Без служебной provenance-аттестации повторная сборка из кэша дает тот же образ:
# с ней ID менялся при каждом запуске, и compose без нужды перезапускал Postgres.
# Локальные образы никуда не публикуются, аттестация им не нужна.
export BUILDX_NO_DEFAULT_ATTESTATIONS=1

# Готовые образы есть только у релизов. Если их нет (свой форк, промежуточный
# коммит) — собираем локально, чтобы обновление не упиралось в реестр.
# Тянем только образы панели. Headscale может стоять из локальной сборки
# (deploy/headscale, NODEROOST_HEADSCALE_IMAGE=local/...), которой в реестре нет:
# общий pull на ней падал, и скрипт пересобирал backend и frontend на месте поверх
# релизных образов. Недостающие образы headscale и caddy тянет шаг ниже.
#
# Собираем на месте ТОЛЬКО если реестр ответил, что такого образа нет. Раньше
# любой сбой pull (сеть, 429, DNS) молча вел к сборке релизных образов на
# сервере - долго, на однопроцессорной машине минутами, и уже не тот образ, что
# проверен и подписан в релизе. NODEROOST_UPDATE_BUILD=1 - собрать на месте
# явно, без реестра.
echo ">> тяну образы…"
PULL_ERR=""
BACKUP_ERR=""
trap 'rm -f "$PULL_ERR" "$BACKUP_ERR"' EXIT
PULL_ERR="$(mktemp)"
BACKUP_ERR="$(mktemp)"
if [ "${NODEROOST_UPDATE_BUILD:-0}" = 1 ]; then
    echo "   NODEROOST_UPDATE_BUILD=1 — собираю на месте"
    docker compose build </dev/null
elif docker compose pull --quiet backend frontend </dev/null 2>"$PULL_ERR"; then
    # The database image is built locally from a pinned base and security packages.
    docker compose build db </dev/null
elif grep -qiE 'manifest unknown|not found|denied' "$PULL_ERR"; then
    sed 's/^/   /' "$PULL_ERR"
    echo "   образов в реестре нет — собираю на месте"
    docker compose build </dev/null
else
    sed 's/^/   /' "$PULL_ERR" >&2
    echo "Не удалось скачать образы из реестра (сеть, лимит запросов?) — обновление остановлено," >&2
    echo "работающие контейнеры и .env не тронуты. Повторите позже: sudo ops/update.sh" >&2
    echo "Собрать образы на месте без реестра: sudo env NODEROOST_UPDATE_BUILD=1 ops/update.sh" >&2
    exit 1
fi

# Остальные образы новой версии (headscale из релиза, caddy у compose.tls.yml)
# раньше тянул только up -d - уже после правки .env: сбой реестра оставлял .env
# на новой версии при старых контейнерах. Тянем их здесь, до правки .env, и только
# отсутствующие: свой образ headscale (local/...) уже лежит локально, в реестр за
# ним не ходим. Образы со сборкой (панель, db) готовы выше. Старый docker compose
# без pull --policy - как раньше, недостающее подтянет up -d.
if [ "${NODEROOST_UPDATE_BUILD:-0}" != 1 ]; then
    PULL_HELP="$(docker compose pull --help </dev/null 2>/dev/null || true)"
    if [[ "$PULL_HELP" == *--policy* && "$PULL_HELP" == *--ignore-buildable* ]]; then
        if ! docker compose pull --quiet --policy missing --ignore-buildable </dev/null 2>"$PULL_ERR"; then
            sed 's/^/   /' "$PULL_ERR" >&2
            echo "Не удалось скачать образы новой версии (headscale, caddy) — обновление остановлено," >&2
            echo "работающие контейнеры и .env не тронуты. Повторите позже: sudo ops/update.sh" >&2
            exit 1
        fi
    else
        echo "   docker compose без pull --policy: недостающие образы подтянет запуск стека"
    fi
    unset PULL_HELP
fi

# Каталоги под ./data на установках до 0.20 созданы от root, а бэкенд теперь
# работает от uid 10001. Без этого шага панель поднимется, но писать бэкапы и
# править конфиг headscale не сможет - и скажет об этом только в логе.
echo ">> проверяю владельца каталогов данных…"
ops/data-owner.sh

# Бэкап перед сменой версии - штатным кодом панели (python -m app.backup), пока
# работает СТАРЫЙ backend: миграции новой версии назад не откатываются, и без
# свежего архива откат упирался в автобэкап многочасовой давности. У версий без
# этой команды `python -m app.backup` молча выходит с 0 и без строки
# NODEROOST_BACKUP= - тогда только предупреждаем. Упавший бэкап останавливает
# обновление до правки .env. NODEROOST_UPDATE_SKIP_BACKUP=1 - пропустить явно.
BACKUP_FILE=""
if [ -n "$NEW" ] && [ "$NEW" != "$CUR" ]; then
    RUNNING=$'\n'"$(docker compose ps --status running --services </dev/null 2>/dev/null || true)"$'\n'
    if [ "${NODEROOST_UPDATE_SKIP_BACKUP:-0}" = 1 ]; then
        echo ">> бэкап перед обновлением пропущен (NODEROOST_UPDATE_SKIP_BACKUP=1)"
    elif [[ "$RUNNING" != *$'\n'backend$'\n'* ]]; then
        echo "   ! backend не запущен — бэкап перед обновлением не сделан," >&2
        echo "     последние архивы автобэкапа: $APP/data/backups" >&2
    else
        echo ">> бэкап перед обновлением…"
        BACKUP_RC=0
        BACKUP_OUT="$(docker compose exec -T backend python -m app.backup </dev/null 2>"$BACKUP_ERR")" \
            || BACKUP_RC=$?
        if [ "$BACKUP_RC" = 0 ] && [[ "$BACKUP_OUT" == *NODEROOST_BACKUP=* ]]; then
            BACKUP_FILE="$(printf '%s\n' "$BACKUP_OUT" | sed -n 's|^NODEROOST_BACKUP=.*/||p' | tail -1)"
            case "$BACKUP_FILE" in
                noderoost-backup-*.tar.gz) ;;
                *) BACKUP_FILE="" ;;
            esac
            echo "   архив: $APP/data/backups/${BACKUP_FILE:-<см. data/backups>}"
        elif [ "$BACKUP_RC" = 0 ] || grep -q 'No module named .\{0,1\}app\.backup' "$BACKUP_ERR"; then
            echo "   ! в работающей версии нет команды бэкапа — бэкап перед обновлением не сделан," >&2
            echo "     последние архивы автобэкапа: $APP/data/backups" >&2
        else
            sed 's/^/   /' "$BACKUP_ERR" >&2
            echo "Бэкап перед обновлением не удался — обновление остановлено, работающие" >&2
            echo "контейнеры и .env не тронуты. Проверьте место на диске и data/backups." >&2
            echo "Обновить без бэкапа: sudo env NODEROOST_UPDATE_SKIP_BACKUP=1 ops/update.sh" >&2
            exit 1
        fi
        unset BACKUP_OUT BACKUP_RC
    fi
fi

# Полный дамп Postgres перед сменой версии. Архив панели выше несет только
# настройки и учетки, а миграции новой версии меняют схему, и старый backend на
# ней уже не стартует (alembic видит незнакомую ревизию). Откат к прежней
# версии без дампа базы означал бы потерю схемы и данных панели. Креды берем из
# окружения контейнера db (их задает compose.yml), в аргументы на хосте пароль
# не попадает. Каталог data/pre-update - только для root: внутри хэши паролей
# и секреты 2FA. Храним три последних дампа. Сбой дампа останавливает
# обновление до правки .env; NODEROOST_UPDATE_SKIP_BACKUP=1 пропускает и его.
DUMP_DIR="$APP/data/pre-update"
DUMP_FILE=""
ALEMBIC_REV=""
db_sh() {  # команда внутри контейнера db с кредами из его окружения
    docker compose exec -T db sh -c \
        'PGPASSWORD="${POSTGRES_PASSWORD:-}"; export PGPASSWORD; U="${POSTGRES_USER:-noderoost}"; D="${POSTGRES_DB:-noderoost}"; '"$1" \
        </dev/null
}
if [ -n "$NEW" ] && [ "$NEW" != "$CUR" ] && [ "${NODEROOST_UPDATE_SKIP_BACKUP:-0}" != 1 ]; then
    RUNNING=$'\n'"$(docker compose ps --status running --services </dev/null 2>/dev/null || true)"$'\n'
    if [[ "$RUNNING" != *$'\n'db$'\n'* ]]; then
        echo "   ! база (сервис db) не запущена — дамп Postgres перед обновлением не сделан" >&2
    else
        echo ">> дамп базы панели перед обновлением…"
        # data/ доступен бэкенду на запись (группа 10001, sticky). Каталог дампов
        # создает root: занятое бэкендом имя (симлинк куда угодно на хосте или
        # свой каталог) - не наш каталог, туда не пишем и оттуда не удаляем.
        mkdir -m 700 "$DUMP_DIR" 2>/dev/null || true
        if [ -L "$DUMP_DIR" ] || [ ! -d "$DUMP_DIR" ] \
           || [ "$(stat -c %u -- "$DUMP_DIR")" != "$(id -u)" ]; then
            echo "$DUMP_DIR - не каталог root (симлинк или чужой каталог) — обновление остановлено," >&2
            echo "работающие контейнеры и .env не тронуты. Удалите его и запустите обновление снова." >&2
            exit 1
        fi
        chmod 700 "$DUMP_DIR"
        ALEMBIC_REV="$(db_sh 'exec psql -U "$U" -d "$D" -tAc "select version_num from alembic_version"' 2>/dev/null \
            | tr -d '\r' | head -1 || true)"
        [[ "$ALEMBIC_REV" =~ ^[A-Za-z0-9_]{1,64}$ ]] || ALEMBIC_REV=""
        DUMP_FILE="noderoost-db-$(printf '%s' "${CUR:-unknown}" | tr -c 'A-Za-z0-9._-' '_')-$(date -u +%Y%m%d-%H%M%S).dump"
        DUMP_RC=0
        ( umask 077; db_sh 'exec pg_dump -U "$U" -d "$D" -Fc' > "$DUMP_DIR/.$DUMP_FILE.part" 2>"$BACKUP_ERR" ) \
            || DUMP_RC=$?
        # Формат custom начинается с PGDMP: пустой или обрезанный вывод - не дамп.
        if [ "$DUMP_RC" = 0 ] && [ "$(head -c 5 "$DUMP_DIR/.$DUMP_FILE.part" 2>/dev/null)" = PGDMP ]; then
            mv -f "$DUMP_DIR/.$DUMP_FILE.part" "$DUMP_DIR/$DUMP_FILE"
            echo "   дамп: $DUMP_DIR/$DUMP_FILE${ALEMBIC_REV:+ (ревизия схемы $ALEMBIC_REV)}"
            # три последних по времени записи, свежий среди них
            find "$DUMP_DIR" -maxdepth 1 -type f -name 'noderoost-db-*.dump' -printf '%T@ %p\n' \
                | sort -rn | tail -n +4 | cut -d' ' -f2- \
                | while IFS= read -r old; do rm -f -- "$old"; done
        else
            rm -f -- "$DUMP_DIR/.$DUMP_FILE.part"
            sed 's/^/   /' "$BACKUP_ERR" >&2
            echo "Дамп базы перед обновлением не удался — обновление остановлено, работающие" >&2
            echo "контейнеры и .env не тронуты. Проверьте место на диске и: docker compose logs db" >&2
            echo "Обновить без бэкапа и дампа: sudo env NODEROOST_UPDATE_SKIP_BACKUP=1 ops/update.sh" >&2
            exit 1
        fi
        unset DUMP_RC
    fi
fi

# Новый мажор Postgres в образе базы: контейнер нового мажора на старом
# кластере не стартует. Помощник переносит данные дампом в новый кластер рядом и
# оставляет старый нетронутым. Нужен и без смены версии (повтор после сбоя) и
# не пропускается NODEROOST_UPDATE_SKIP_BACKUP. Сбой - до правки .env.
echo ">> проверяю версию Postgres…"
PG_FROM=""
PG_RESULT="$(mktemp)"
trap 'rm -f "$PULL_ERR" "$BACKUP_ERR" "$PG_RESULT"' EXIT
if ! NODEROOST_PG_UPGRADE_RESULT="$PG_RESULT" bash ops/pg-major-upgrade.sh; then
    echo "Перенос базы на новую версию Postgres не удался — обновление остановлено," >&2
    echo ".env не тронут, база осталась на прежней версии Postgres (см. выше)." >&2
    exit 1
fi
PG_FROM="$(tr -cd '0-9' < "$PG_RESULT")"

# Подсказка ручного отката: при сбое после правки .env (ловушка ERR ниже) и
# если новая версия не ответила на /api/health.
rollback_hint() {
    local prev_desc
    prev_desc="$(git describe --tags --exact-match "$PREV_REF" 2>/dev/null || printf '%s' "$PREV_REF")"
    echo "Было: версия ${CUR:-?}${prev_desc:+, код $prev_desc}${ALEMBIC_REV:+, ревизия схемы базы $ALEMBIC_REV}. Ручной откат:" >&2
    [ -z "$prev_desc" ] || echo "  git -C $APP checkout $prev_desc" >&2
    echo "  в $APP/.env: NODEROOST_VERSION=${CUR:-<прежняя>}" >&2
    if [ -n "$PG_FROM" ]; then
        # Образ базы собирается локально: без пересборки прежний код остался бы
        # на образе нового мажора. Старый кластер с данными и схемой на момент
        # переноса лежит рядом, его и поднимет прежний образ.
        echo "  база: кластер Postgres $PG_FROM до переноса не тронут ($APP/data/postgres/$PG_FROM)," >&2
        echo "  прежняя версия поднимется на нем после пересборки образа базы:" >&2
        echo "  затем: cd $APP && docker compose build db && docker compose up -d" >&2
        return 0
    fi
    if [ -n "$DUMP_FILE" ]; then
        # Старый backend не стартует на схеме новой версии: базу возвращаем из
        # дампа до запуска прежней версии.
        echo "  база - из дампа, снятого перед обновлением (прежняя схема):" >&2
        echo "    cd $APP && docker compose stop backend" >&2
        # Схему пересоздаем целиком: pg_restore --clean убирает только то, что
        # есть в дампе, а таблицы новой миграции оставались, и следующее
        # обновление падало на «already exists».
        echo "    docker compose exec -T db psql -U noderoost -d noderoost -v ON_ERROR_STOP=1 -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;'" >&2
        echo "    docker compose exec -T db pg_restore -U noderoost -d noderoost --exit-on-error < $DUMP_DIR/$DUMP_FILE" >&2
    fi
    echo "  затем: cd $APP && docker compose up -d" >&2
    echo "Если миграция базы успела пройти, старая версия без возврата базы может не подняться -" >&2
    if [ -n "$BACKUP_FILE" ]; then
        echo "тогда восстановление из бэкапа, снятого перед обновлением:" >&2
        echo "  sudo ops/restore.sh data/backups/$BACKUP_FILE" >&2
    else
        echo "тогда восстановление из бэкапа: sudo ops/restore.sh data/backups/<архив>" >&2
    fi
}

if [ -n "$NEW" ] && [ "$NEW" != "$CUR" ]; then
    if grep -q '^NODEROOST_VERSION=' .env; then
        sed -i "s|^NODEROOST_VERSION=.*|NODEROOST_VERSION=$NEW|" .env
    else
        printf '\nNODEROOST_VERSION=%s\n' "$NEW" >> .env
    fi
fi
# С этого места .env уже на новой версии. Раньше сбой любой команды ниже (up -d,
# помощники) по set -e завершал скрипт без слова о том, как вернуться назад.
trap 'rc=$?; echo "Обновление прервано (строка $LINENO, код $rc) — новая версия могла не подняться." >&2; rollback_hint; exit $rc' ERR

# IPv6 в сети контейнеров (compose.ipv6.yml): без него клиент по IPv6 виден
# панели как адрес шлюза Docker. Помощник сам решает, можно ли его включить, и
# при смене режима удаляет контейнеры панели и сеть - up -d ниже поднимет стек
# заново. Его сбой не повод бросать обновление: up -d все равно нужен.
echo ">> сеть контейнеров и IPv6…"
if ! bash ops/ipv6-net.sh; then
    echo "   ! переключить сеть не удалось — поднимаю стек как есть" >&2
fi

echo ">> поднимаю стек…"
docker compose up -d </dev/null

# Хостовые помощники живут ВНЕ каталога панели и сами не обновятся. Ставим их и
# тем, у кого их не было: на установках 0.1.x помощников не существовало, и после
# обновления панель писала «headscale перезапускается», хотя перезапускать его
# было некому — правка DNS ложилась в конфиг и не вступала в силу.
#
# Скрипт кладем во временный файл рядом и переименовываем: запись поверх
# (sed > файл) меняла байты под уже работающим root-скриптом (сторож из cron,
# hs-apply от systemd), и sh дочитывал смесь старой и новой версии.
put_helper() {  # приемник, затем команда, которая печатает содержимое
    local dst="$1" tmp
    shift
    tmp="$(mktemp "${dst%/*}/.${dst##*/}.XXXXXX")" || return 1
    if "$@" > "$tmp" && chmod 755 "$tmp" && mv -f "$tmp" "$dst"; then
        return 0
    fi
    rm -f "$tmp"
    return 1
}
if mkdir -p /lib65/noderoost 2>/dev/null; then
    echo ">> ставлю/обновляю помощники в /lib65/noderoost…"
    sh ops/install-alert-helper.sh
    for f in hs-apply.sh hs-logs.sh; do
        put_helper "/lib65/noderoost/$f" sed "s|^APP_DIR=.*|APP_DIR=$APP|" "ops/$f"
    done
    # Сторож ставим и тем, у кого его ещё не было: на установках старше 0.2.2 его
    # просто не существовало, а обновление — единственный момент, когда он там
    # появится.
    put_helper /lib65/noderoost/panel-watchdog.sh \
        sed "s|^APP_ROOT=.*|APP_ROOT=\"\${NODEROOST_APP:-$APP}\"|" ops/panel-watchdog.sh
    if [ ! -f /etc/cron.d/noderoost-watchdog ]; then
        echo '*/5 * * * * root /lib65/noderoost/panel-watchdog.sh' \
            > /etc/cron.d/noderoost-watchdog
        chmod 644 /etc/cron.d/noderoost-watchdog
    fi
    # Выгрузка бекапов наружу: ставим только тем, у кого уже есть
    # реквизиты. Сам скрипт обновляем всегда: в нем правки релиза, а живет
    # он вне каталога панели и сам не обновится.
    if [ -r /lib65/noderoost/offsite.env ]; then
        put_helper /lib65/noderoost/backup-offsite.sh \
            sed "s|^APP_ROOT=.*|APP_ROOT=\"\${NODEROOST_APP:-$APP}\"|" ops/backup-offsite.sh
        if [ ! -f /etc/cron.d/noderoost-offsite ]; then
            echo '30 3 * * * root /lib65/noderoost/backup-offsite.sh' \
                > /etc/cron.d/noderoost-offsite
            chmod 644 /etc/cron.d/noderoost-offsite
        fi
    fi
    # systemd-юниты помощников: могли поменяться вместе с релизом, а на старых
    # установках их просто нет — тогда ставим впервые
    for u in noderoost-hs-apply noderoost-hs-logs; do
        for ext in path service; do
            sed "s|/app/noderoost|$APP|g; s|/opt/noderoost|$APP|g" \
                "ops/$u.$ext" > "/etc/systemd/system/$u.$ext"
        done
    done
    systemctl daemon-reload 2>/dev/null || true
    systemctl enable --now noderoost-hs-apply.path noderoost-hs-logs.path \
        >/dev/null 2>&1 || true
fi

# up -d возвращает 0, как только контейнеры созданы. Упавшая миграция при этом
# крутит backend в рестартах, а скрипт печатал «ГОТОВО». Ждем ответа /api/health
# (503 при мертвой БД - тоже провал), как install.sh и restore.sh.
echo ">> жду готовности backend…"
deadline=$((SECONDS + 300))
until docker compose exec -T backend python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" >/dev/null 2>&1 </dev/null; do
    if [ "$SECONDS" -ge "$deadline" ]; then
        echo "backend не ответил на /api/health за 5 минут — обновление НЕ завершено." >&2
        docker compose logs --tail 30 backend </dev/null >&2 || true
        rollback_hint
        exit 1
    fi
    sleep 3
done

echo ">> ГОТОВО. Проверьте: docker compose ps ; версия внизу страницы панели."
