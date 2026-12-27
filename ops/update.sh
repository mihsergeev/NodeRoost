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
# Если новая версия не поднялась, скрипт сам возвращает прежнюю: код, .env, образ
# базы, а при необходимости схему базы панели и базу headscale. Код выхода тогда 1.
# NODEROOST_UPDATE_NO_ROLLBACK=1 - оставить как есть и только показать, как
# вернуться руками.
#
set -euo pipefail
# С umask 027/077 у администратора новые файлы не читались бы из контейнеров.
umask 022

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

# Каталог дампов и журналов. data/ доступен бэкенду на запись (группа 10001,
# sticky), а каталог создает root: занятое бэкендом имя (симлинк куда угодно на
# хосте или свой каталог) - не наш каталог, туда не пишем и оттуда не удаляем.
DUMP_DIR="$APP/data/pre-update"
own_dump_dir() {
    mkdir -m 700 "$DUMP_DIR" 2>/dev/null || true
    [ ! -L "$DUMP_DIR" ] && [ -d "$DUMP_DIR" ] && [ "$(stat -c %u -- "$DUMP_DIR")" = "$(id -u)" ] \
        && chmod 700 "$DUMP_DIR"
}

# Второй запуск рядом с идущим обновлением или откатом (SSH оборвался, админ зашел
# снова) видел «версия та же» и печатал «ГОТОВО», а откат тем временем возвращал
# прежнюю. Тот же замок берет ops/restore.sh. Дескриптор наследуют перезапуск
# скрипта новой версией и рабочий процесс ниже.
# Имя - по настоящему пути: через симлинк на каталог замок был бы другим. Открыть
# его может только root, иначе любой пользователь держал бы замок и не давал обновиться.
LOCK="/run/noderoost-update-$(printf '%s' "$(pwd -P)" | cksum | cut -d' ' -f1).lock"
if [ -z "${NODEROOST_UPDATE_LOCKED:-}" ] && command -v flock >/dev/null 2>&1 \
   && ( umask 077; : >> "$LOCK" ) 2>/dev/null && chmod 600 "$LOCK" && exec 8>>"$LOCK"; then
    if ! flock -n 8; then
        echo "Обновление, откат или восстановление этой панели уже идет - дождитесь конца." >&2
        echo "Ход обновления: $DUMP_DIR/update.log" >&2
        exit 1
    fi
    export NODEROOST_UPDATE_LOCKED=1
fi

if [ "$(id -u)" != 0 ] && [ ! -w .env ]; then
    echo "Нужны права root: sudo ops/update.sh" >&2
    exit 1
fi

# Локальные правки в рабочем дереве молча затирать нельзя — они могут быть
# осмысленными (свой Caddyfile, патч). Останавливаемся и говорим прямо.
if [ -e .git ]; then
    GIT_RC=0
    GIT_ERR="$(git diff --quiet HEAD 2>&1)" || GIT_RC=$?
    if [ "$GIT_RC" = 1 ]; then
        echo "В $APP есть незакоммиченные изменения — обновление остановлено."
        echo "Посмотреть их: cd $APP && sudo git diff HEAD"
        echo "Обновиться и вернуть их на место:"
        echo "  cd $APP && sudo git stash && sudo ops/update.sh && sudo git stash pop"
        echo "Если меняли Caddyfile, после этого: sudo docker compose restart caddy"
        exit 1
    elif [ "$GIT_RC" != 0 ]; then
        # Не правки, а отказ git: чаще всего каталог принадлежит другому пользователю.
        echo "git не смог проверить $APP — обновление остановлено:" >&2
        printf '%s\n' "$GIT_ERR" >&2
        exit 1
    fi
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
[ -n "${NODEROOST_UPDATE_WORKER:-}" ] || echo ">> забираю свежий код…"
# Перейти на $1. Сорвалось на полпути (кончилось место) - вернуть каталог как был:
# иначе следующий запуск видел «незакоммиченные изменения», которых никто не делал.
move_code() {
    local file base keep=()
    if ! git merge-base --is-ancestor HEAD "$1" && ! git merge-base --is-ancestor "$1" HEAD; then
        base="$(git merge-base HEAD "$1" || true)"
        echo "В $APP есть свои коммиты, которых нет в NodeRoost: обновить код поверх них нельзя." >&2
        if [ -n "$base" ]; then
            echo "Панель не тронута. Обновиться и вернуть эти правки на место:" >&2
            echo "  cd $APP && sudo git diff --output=.git/my.patch $base HEAD && sudo git reset --hard $base" >&2
            echo "  sudo ops/update.sh && sudo git apply --3way .git/my.patch" >&2
        fi
        return 1
    fi
    while IFS= read -r -d '' file; do
        # свой файл админа под именем нового: git откажется сам, его не трогаем
        if [ -e "$file" ] || [ -L "$file" ]; then keep+=("$file"); fi
    done < <(git diff -z --name-only --diff-filter=A HEAD "$1" 2>/dev/null)
    git merge --ff-only "$1" && return 0
    [ "$(git rev-parse HEAD)" = "$PREV_REF" ] || return 1
    while IFS= read -r -d '' file; do
        case " ${keep[*]-} " in *" $file "*) continue ;; esac
        rm -f -- "$file"
    done < <(git diff -z --name-only --diff-filter=A "$PREV_REF" "$1" 2>/dev/null)
    if git diff --quiet HEAD || git reset -q --hard "$PREV_REF"; then
        echo "Код не обновился, каталог возвращен как был. Панель работает на прежней версии." >&2
    else
        echo "Код обновился не до конца. Освободите место на диске и выполните в $APP:" >&2
        echo "  git reset --hard $PREV_REF && sudo ops/update.sh" >&2
    fi
    return 1
}
if [ -e .git ] && [ -z "${NODEROOST_UPDATE_WORKER:-}" ]; then
    # Установщик до 0.39 клонировал с обрезанной историей: новый тег в ней не
    # связан со старым, и слияние отказывало.
    if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
        git fetch --unshallow --tags origin
    fi
    if git symbolic-ref -q HEAD >/dev/null; then
        git fetch --tags
        move_code '@{upstream}'
    else
        # The installer checks out a release tag, leaving HEAD detached.
        git fetch --tags origin
        TAG="$(git tag --sort=-version:refname | awk '/^v[0-9]+\.[0-9]+\.[0-9]+$/ && !found { print; found=1 }')"
        [ -n "$TAG" ] || { echo "Не найден тег стабильного релиза."; exit 1; }
        move_code "refs/tags/$TAG"
    fi
fi

# bash уже читает этот файл, и после обновления кода процесс продолжил бы старую
# версию скрипта: исправления в самом update.sh вступали бы в силу только со
# следующего обновления. Если скрипт изменился, продолжаем его новой версией.
if [ -z "${NODEROOST_UPDATE_REEXEC:-}" ] && [ "$(cksum < ops/update.sh)" != "$SELF_SUM" ]; then
    echo ">> скрипт обновления изменился — продолжаю новой версией"
    NODEROOST_UPDATE_REEXEC=1 NODEROOST_UPDATE_PREV="$PREV_REF" exec bash ops/update.sh "$@"
fi

# Дальше обновление меняет установку, и от терминала оно зависеть не должно. SSH
# обрывался, docker compose вставал на записи в терминал, который никто не читает
# (sudo-rs в Ubuntu 26.04), и ни обновление, ни откат не доходили до конца. Без
# терминала (ssh host 'sudo ops/update.sh') то же: docker compose не может писать в
# закрытый канал, и откат вставал на первом шаге. Поэтому работает отдельный процесс
# в своей сессии с выводом в файл, а здесь этот файл только показываем.
if [ -z "${NODEROOST_UPDATE_WORKER:-}" ] && command -v setsid >/dev/null 2>&1 && own_dump_dir; then
    LOG="$DUMP_DIR/update.log"
    MARK="$LOG.rollback"  # есть - уже идет откат, прерывать его нельзя
    rm -f -- "$LOG" "$MARK" "$LOG.code"
    ( umask 077; : > "$LOG" )
    echo ">> обновление не зависит от терминала: обрыв SSH его не прервет, ход - в $LOG"
    NODEROOST_UPDATE_WORKER="$MARK" NODEROOST_UPDATE_PREV="$PREV_REF" \
        setsid bash -c 'trap : TERM; bash ops/update.sh "$@"; RC=$?; echo "$RC" > "$0"; exit "$RC"' \
        "$LOG.code" "$@" </dev/null >>"$LOG" 2>&1 &
    WORKER=$!
    ASKED=0
    stop_worker() {
        if [ "$ASKED" = 1 ] || [ -e "$MARK" ]; then
            echo ">> возвращаю прежнюю версию, это нужно довести до конца…" 2>/dev/null || true
            return 0
        fi
        ASKED=1
        # Сначала сигнал: с «| tee» Ctrl+C убивает и tee, и на выводе сообщения этот
        # процесс умирал, не остановив обновление.
        kill -TERM -- "-$WORKER" 2>/dev/null || true
        echo ">> прерываю обновление…" 2>/dev/null || true
    }
    trap '' PIPE
    trap stop_worker INT TERM
    tail -n +1 -f --pid="$WORKER" "$LOG" &
    TAIL=$!
    while :; do
        RC=0
        wait "$WORKER" || RC=$?
        [ "$RC" -gt 128 ] && kill -0 "$WORKER" 2>/dev/null || break
    done
    trap '' INT TERM
    # Ctrl+C мог прийти, когда процесс уже закончил: тогда это код сигнала.
    [ "$RC" -le 128 ] || RC="$(cat "$LOG.code" 2>/dev/null || echo "$RC")"
    wait "$TAIL" || true
    rm -f -- "$MARK" "$LOG.code"
    # Журнал лежит на том же диске: когда место кончилось, причины в нем нет.
    if [ "$RC" != 0 ] && [ "$(df -Pk "$DUMP_DIR" 2>/dev/null | awk 'NR==2 {print $4 + 0}')" -lt 10240 ] 2>/dev/null; then
        echo "На диске с $APP почти не осталось места - освободите его и запустите обновление снова." >&2
    fi
    exit "$RC"
fi
# До правки .env прерывание - просто выход, но после того, как закончит текущая
# команда: перенос базы Postgres возвращает остановленные сервисы сам.
trap 'exit 143' INT TERM HUP

# Остановка до правки .env возвращает и код, и образ базы. С новым кодом и прежним
# .env панель работала, но docker compose up -d поднимал Postgres нового мажора на
# старом кластере, а DNS из панели не применялся: образа нового headscale нет.
PULL_ERR=""
BACKUP_ERR=""
PG_RESULT=""
DUMP_FILE=""
DB_IMAGE=""
DB_KEPT=0      # прежний образ базы сохранен под меткой $DB_IMAGE-rollback
UNTOUCHED=1    # .env еще не менялся
on_exit() {
    local rc=$?
    trap '' INT TERM HUP PIPE
    if [ "$UNTOUCHED" = 1 ] && [ "$rc" != 0 ] && { [ -z "$PG_RESULT" ] || [ ! -s "$PG_RESULT" ]; }; then
        [ -z "$DUMP_FILE" ] || rm -f -- "$DUMP_DIR/.$DUMP_FILE.part"
        [ "$DB_KEPT" = 0 ] || [ "$RESUME" = 1 ] || docker tag "$DB_IMAGE-rollback" "$DB_IMAGE" </dev/null >/dev/null 2>&1 || true
        if [ -n "$PREV_REF" ] && [ "$(git rev-parse -q --verify HEAD 2>/dev/null || true)" != "$PREV_REF" ]; then
            git reset -q --keep "$PREV_REF" >/dev/null 2>&1 \
                && echo "Код панели возвращен к прежнему, следующий запуск заберет новый снова." >&2 || true
        fi
    fi
    rm -f -- "$PULL_ERR" "$BACKUP_ERR" "$PG_RESULT"
}
trap on_exit EXIT

# В .env пароль базы, секрет сессий и ключ headscale. При установке без скрипта
# (cp .env.example .env) файл мог читать любой пользователь сервера.
chmod o-rwx .env

# Пропуск между caddy-docker-proxy и nginx фронта (compose.caddy.yml): без него
# compose в этом режиме не стартует. Создаем один раз до первого вызова compose,
# дальше значение не меняется. С compose.tls.yml он лежит в .env без дела.
if ! grep -q '^NODEROOST_EDGE_SECRET=[^[:cntrl:]]' .env; then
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

# Опечатка в списке адресов (запятая, /33) не дает Caddy стартовать, а с ним пропадают
# и панель, и control-сервер. Пока контейнер не пересоздан, это незаметно.
valid_ip() {
    local ip="${1%/*}" max=128 o IFS=.
    if [[ "$ip" =~ ^(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}$ ]]; then
        max=32
        for o in $ip; do [ "$o" -le 255 ] || return 1; done
    elif ! [[ "$ip" =~ ^[0-9A-Fa-f:.]+$ && "$ip" == *:*:* ]]; then
        return 1
    fi
    [ "$ip" = "$1" ] || { [[ "${1#*/}" =~ ^[0-9]{1,3}$ ]] && [ "$((10#${1#*/}))" -le "$max" ]; }
}
for a in $(sed -n 's/^NODEROOST_ALLOW_IPS=//p' .env | tail -1 | sed 's/[[:space:]]#.*//' | tr -d "\r\"'"); do
    if [ "$a" != private_ranges ] && ! valid_ip "$a"; then
        echo "NODEROOST_ALLOW_IPS в $APP/.env: «$a» - не адрес и не подсеть. Нужны адреса через" >&2
        echo "пробел, например: 203.0.113.10 198.51.100.0/24. С этой ошибкой Caddy не запустится." >&2
        exit 1
    fi
done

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

# ── что было до обновления ──────────────────────────────────────────────────
compose_running() { docker compose ps --status running --services </dev/null 2>/dev/null || true; }
backend_ok() {
    docker compose exec -T backend python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" >/dev/null 2>&1 </dev/null
}
# Контейнер сервиса, но не одноразовый (compose run): перенос базы, убитый kill -9,
# оставляет свой, и откат брал образ нового Postgres вместо образа настоящей базы.
service_ctr() {
    local id
    for id in $(docker compose ps -aq "$1" </dev/null 2>/dev/null || true); do
        [ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.oneoff"}}' "$id" </dev/null 2>/dev/null || true)" != True ] || continue
        echo "$id"
        return 0
    done
}
service_image() {  # образ, на котором стоит контейнер сервиса; второй аргумент - поле
    local id
    id="$(service_ctr "$1")"
    [ -z "$id" ] || docker inspect -f "{{${2:-.Image}}}" "$id" </dev/null 2>/dev/null || true
}
service_restarts() {  # "сервис число_рестартов" по контейнерам панели
    local ids
    ids="$(docker compose ps -aq </dev/null 2>/dev/null || true)"
    # shellcheck disable=SC2086  # список id
    [ -z "$ids" ] || docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}} {{.RestartCount}}' $ids </dev/null 2>/dev/null || true
}

NEW="$(sed -n 's/^NODEROOST_VERSION=//p' .env.example | tail -1 | tr -d "\r\"' ")"
# compose принимает и кавычки, и перевод строки Windows, а с ними версия казалась
# неизвестной, и автоматического отката не было.
CUR="$(sed -n 's/^NODEROOST_VERSION=//p' .env | tail -1 | tr -d "\r\"' ")"

# Прошлый запуск убили (kill -9, перезагрузка) после правки .env: версия в нем уже
# новая, и без этой записи возвращаться было некуда. Старую запись не берем: за
# сутки панель могли починить руками, и дамп в ней уже не тот.
STATE="$DUMP_DIR/update.state"
state_get() { sed -n "s/^$1=//p" "$STATE" | tail -1 | tr -cd 'A-Za-z0-9 ._:/-'; }
RESUME=0
# Работает ли версия, на которой запуск убили: не только backend, но и все, что
# работало до обновления. Две проверки - против сервиса, который падает по кругу.
survived() {
    local svc now known before
    [[ "$(service_image backend .Config.Image)" == *":$CUR" ]] && backend_ok || return 1
    known=$'\n'"$(docker compose config --services </dev/null 2>/dev/null || true)"$'\n'
    before="$(service_restarts)"
    sleep 5
    now=$'\n'"$(compose_running)"$'\n'
    for svc in $(state_get running); do
        [[ "$known" != *$'\n'"$svc"$'\n'* ]] || [[ "$now" == *$'\n'"$svc"$'\n'* ]] || return 1
    done
    [ "$(service_restarts)" = "$before" ]
}
if [ -f "$STATE" ] && [ ! -L "$STATE" ] && own_dump_dir; then
    WAS_FROM="$(state_get from)"
    WAS_TO="$(state_get to)"
    if [ -n "$WAS_FROM" ] && [ "$WAS_FROM" != "$NEW" ] && [ -n "$(find "$STATE" -mmin -1440 2>/dev/null)" ] \
       && { [ "$CUR" = "$WAS_TO" ] || [ "$CUR" = "$WAS_FROM" ]; } \
       && ! survived; then
        RESUME=1
        CUR="$WAS_FROM"
        echo ">> прошлое обновление с $WAS_FROM на $WAS_TO оборвалось — довожу до конца, при неудаче верну $WAS_FROM"
    else
        rm -f -- "$STATE"
    fi
    unset WAS_FROM WAS_TO
fi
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
PULL_ERR="$(mktemp)"
BACKUP_ERR="$(mktemp)"
# Сборка забирает метку образа базы себе, и прежний образ Docker может удалить, даже
# если на нем работает контейнер. Оставляем ему свою метку - для отката.
DB_IMAGE="$(docker compose config --images db </dev/null 2>/dev/null | tail -1 || true)"
DB_OLD_ID="$(service_image db)"
if [ -n "$DB_IMAGE" ]; then
    if [ "$RESUME" = 1 ] && docker image inspect "$DB_IMAGE-rollback" </dev/null >/dev/null 2>&1; then
        DB_KEPT=1
    elif [ -n "$DB_OLD_ID" ] && docker tag "$DB_OLD_ID" "$DB_IMAGE-rollback" </dev/null 2>/dev/null; then
        DB_KEPT=1
    fi
fi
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

published() {  # коммит есть в тегах или на origin, то есть не локальный
    [ -n "$(git for-each-ref --contains "$1" --count=1 refs/tags refs/remotes 2>/dev/null)" ]
}
WAS_RUNNING="$(compose_running)"
RESTARTS_BEFORE="$(service_restarts)"
# Почему автоматический откат невозможен; пусто - возможен.
NO_ROLLBACK=""
ROLLBACK_REF=""
CF_BEFORE="$(sed -n 's/^COMPOSE_FILE=//p' .env | tail -1)"
if [ -z "$NEW" ] || [ "$NEW" = "$CUR" ]; then
    NO_ROLLBACK="версия не менялась"
elif [ "${NODEROOST_UPDATE_NO_ROLLBACK:-0}" = 1 ]; then
    NO_ROLLBACK="отключен (NODEROOST_UPDATE_NO_ROLLBACK=1)"
elif ! [[ "$CUR" =~ ^[A-Za-z0-9._-]+$ ]]; then
    NO_ROLLBACK="прежняя версия неизвестна"
elif [ "$RESUME" = 1 ]; then
    ROLLBACK_REF="$(git rev-parse -q --verify "$(state_get ref)^{commit}" 2>/dev/null || true)"
    [ -n "$ROLLBACK_REF" ] || NO_ROLLBACK="в git нет кода версии $CUR"
    CF_BEFORE="$(state_get compose_file)"
    WAS_RUNNING="$(state_get running | tr ' ' '\n')"
else
    # Коммит, на котором панель работала. Если код обновили раньше руками (git
    # pull или merge, а потом update.sh), исходный коммит уже новый: ищем прежний
    # в reflog. Тег версии - только когда своих коммитов нет: на нем пропали бы
    # правки админа, например свой Caddyfile.
    if [ -e .git ]; then
        for ref in "$PREV_REF" $(git log -g -n 200 --format=%H HEAD 2>/dev/null || true) \
                   $(! published HEAD || echo "refs/tags/v$CUR"); do
            [ -n "$ref" ] || continue
            ref="$(git rev-parse -q --verify "$ref^{commit}" 2>/dev/null || true)"
            [ -n "$ref" ] || continue
            if [ "$(git show "$ref:.env.example" 2>/dev/null | sed -n 's/^NODEROOST_VERSION=//p' | head -1)" = "$CUR" ]; then
                ROLLBACK_REF="$ref"
                break
            fi
        done
    fi
    if [ -z "$ROLLBACK_REF" ]; then
        NO_ROLLBACK="в git нет кода версии $CUR"
    elif ! backend_ok && ! { sleep 3; backend_ok; }; then
        NO_ROLLBACK="панель не отвечала и до обновления"
    fi
fi
if [ -n "$NO_ROLLBACK" ] && [ "$NEW" != "$CUR" ]; then
    echo "   ! если новая версия не поднимется, автоматического отката не будет: $NO_ROLLBACK" >&2
fi

# Headscale другой версии при старте переделывает свою базу, и прежняя версия на
# ней уже не поднимется: перед таким обновлением нужна копия базы. Место под нее
# (и под возврат) проверяем сейчас, пока ничего не остановлено.
HS_LIB="$APP/data/headscale/lib"
HS_CHANGED=0       # headscale новой версии уже мог тронуть свою базу
HS_NEW_IMAGE=0
HS_STOPPED=0
HS_DIR=""
HS_SNAP=""
if [ "$RESUME" = 1 ]; then
    HS_SNAP="$(state_get headscale)"
    if [ -n "$HS_SNAP" ] && [ -d "$HS_SNAP" ]; then HS_CHANGED=1; HS_NEW_IMAGE=1; else HS_SNAP=""; fi
fi
hs_files() {  # база и ее журналы: только обычные файлы, симлинк не копируем
    local f
    for f in "$1"/db.sqlite "$1"/db.sqlite-wal "$1"/db.sqlite-shm; do
        if [ -f "$f" ] && [ ! -L "$f" ]; then printf '%s\n' "$f"; fi
    done
}
HS_OLD_ID="$(service_image headscale)"
HS_REF="$(docker compose config --images headscale </dev/null 2>/dev/null | tail -1 || true)"
HS_NEW_ID=""
[ -z "$HS_REF" ] || HS_NEW_ID="$(docker image inspect -f '{{.Id}}' "$HS_REF" </dev/null 2>/dev/null || true)"
if [ -z "$HS_SNAP" ] && [ -n "$HS_OLD_ID" ] && [ "$HS_OLD_ID" != "$HS_NEW_ID" ]; then
    HS_NEW_IMAGE=1
    HS_NEED="$(hs_files "$HS_LIB" | tr '\n' '\0' | du -ck --files0-from=- 2>/dev/null | tail -1 | cut -f1 || true)"
    HS_FREE="$(df -Pk "$APP/data" 2>/dev/null | awk 'NR==2 {print $4}' || true)"
    if [[ "$HS_NEED" =~ ^[0-9]+$ && "$HS_FREE" =~ ^[0-9]+$ ]] && [ "$HS_FREE" -lt $((HS_NEED * 2 + 65536)) ]; then
        echo "Мало места для копии базы headscale: нужно $(((HS_NEED * 2 + 65536) / 1024)) МБ, свободно $((HS_FREE / 1024)) МБ." >&2
        echo "Обновление остановлено, работающие контейнеры и .env не тронуты." >&2
        exit 1
    fi
    if [ -z "$(hs_files "$HS_LIB")" ]; then
        echo "   ! headscale меняет версию, а его базы в $HS_LIB нет — копии не будет" >&2
    fi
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
if [ "$RESUME" = 1 ]; then
    BACKUP_FILE="$(state_get backup)"
elif [ -n "$NEW" ] && [ "$NEW" != "$CUR" ]; then
    RUNNING=$'\n'"$WAS_RUNNING"$'\n'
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
ALEMBIC_REV=""
db_sh() {  # команда внутри контейнера db с кредами из его окружения
    docker compose exec -T db sh -c \
        'PGPASSWORD="${POSTGRES_PASSWORD:-}"; export PGPASSWORD; U="${POSTGRES_USER:-noderoost}"; D="${POSTGRES_DB:-noderoost}"; '"$1" \
        </dev/null
}
db_revision() {
    local rev
    rev="$(db_sh 'exec psql -U "$U" -d "$D" -tAc "select version_num from alembic_version"' 2>/dev/null \
        | tr -d '\r' | head -1 || true)"
    [[ "$rev" =~ ^[A-Za-z0-9_]{1,64}$ ]] && printf '%s' "$rev" || true
}
# Ревизия нужна и без дампа: по ней откат видит, менялась ли схема.
if [ "$RESUME" = 1 ]; then
    # В базе уже могла пройти миграция новой версии: нужен тот дамп, а не новый.
    ALEMBIC_REV="$(state_get revision)"
    DUMP_FILE="$(state_get dump)"
    [ -n "$DUMP_FILE" ] && [ -s "$DUMP_DIR/$DUMP_FILE" ] || DUMP_FILE=""
elif [[ $'\n'"$WAS_RUNNING"$'\n' == *$'\n'db$'\n'* ]] && [ "$NEW" != "$CUR" ]; then
    ALEMBIC_REV="$(db_revision)"
fi
if [ "$RESUME" = 0 ] && [ -n "$NEW" ] && [ "$NEW" != "$CUR" ] && [ "${NODEROOST_UPDATE_SKIP_BACKUP:-0}" != 1 ]; then
    RUNNING=$'\n'"$WAS_RUNNING"$'\n'
    if [[ "$RUNNING" != *$'\n'db$'\n'* ]]; then
        echo "   ! база (сервис db) не запущена — дамп Postgres перед обновлением не сделан" >&2
    else
        echo ">> дамп базы панели перед обновлением…"
        if ! own_dump_dir; then
            echo "$DUMP_DIR - не каталог root (симлинк или чужой каталог) — обновление остановлено," >&2
            echo "работающие контейнеры и .env не тронуты. Удалите его и запустите обновление снова." >&2
            exit 1
        fi
        # недописанные дампы от убитых запусков
        find "$DUMP_DIR" -maxdepth 1 -type f -name '*noderoost-db-*.part' -delete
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

# Сервис, который и до обновления падал и перезапускался, мог попасть в список
# случайно: оставляем те, что работают и сейчас и за это время не рестартовали.
# Дальше перенос базы остановит backend. После оборванного запуска список - из записи.
if [ "$RESUME" = 0 ]; then
WAS_RUNNING="$(grep -Fxf <(compose_running) <<< "$WAS_RUNNING" || true)"
FLAPPING=""
RESTARTS_NOW="$(service_restarts)"
[ -z "$RESTARTS_NOW" ] || FLAPPING="$(grep -vFxf <(printf '%s\n' "$RESTARTS_NOW") <<< "$RESTARTS_BEFORE" | cut -d' ' -f1 || true)"
[ -z "$FLAPPING" ] || WAS_RUNNING="$(grep -vFxf <(printf '%s\n' "$FLAPPING") <<< "$WAS_RUNNING" || true)"
fi

# Новый мажор Postgres в образе базы: контейнер нового мажора на старом
# кластере не стартует. Помощник переносит данные дампом в новый кластер рядом и
# оставляет старый нетронутым. Нужен и без смены версии (повтор после сбоя) и
# не пропускается NODEROOST_UPDATE_SKIP_BACKUP. Сбой - до правки .env.
echo ">> проверяю версию Postgres…"
PG_FROM=""
PG_RESULT="$(mktemp)"
if ! NODEROOST_PG_UPGRADE_RESULT="$PG_RESULT" bash ops/pg-major-upgrade.sh; then
    echo "Перенос базы на новую версию Postgres не удался — обновление остановлено," >&2
    echo ".env не тронут, база осталась на прежней версии Postgres (см. выше)." >&2
    if compose_running | grep -qx backend; then
        echo "Запущена прежняя версия панели. Устраните причину и повторите: sudo ops/update.sh" >&2
    else
        echo "Панель сейчас НЕ работает. Устраните причину, запустите ее: docker compose start db backend" >&2
        echo "и после этого повторите: sudo ops/update.sh" >&2
    fi
    exit 1
fi
PG_FROM="$(sed -n 1p "$PG_RESULT" | tr -cd '0-9')"
PG_TO="$(sed -n 2p "$PG_RESULT" | tr -cd '0-9')"
if [ "$RESUME" = 1 ] && [ -z "$PG_FROM" ]; then
    PG_FROM="$(state_get pg_from)"
    PG_TO="$(state_get pg_to)"
fi

# Подсказка ручного отката: при сбое после правки .env (ловушка ERR ниже) и
# если новая версия не ответила на /api/health.
rollback_hint() {
    local prev_desc ref="${ROLLBACK_REF:-$PREV_REF}"
    prev_desc="$(git describe --tags --exact-match "$ref" 2>/dev/null || printf '%s' "$ref")"
    echo "Было: версия ${CUR:-?}${prev_desc:+, код $prev_desc}${ALEMBIC_REV:+, ревизия схемы базы $ALEMBIC_REV}. Ручной откат:" >&2
    [ -z "$prev_desc" ] || echo "  git -C $APP checkout $prev_desc" >&2
    if [ -n "$HS_SNAP" ]; then
        echo "  база headscale до обновления (прежняя версия headscale на новой базе не стартует):" >&2
        echo "    cd $APP && docker compose stop headscale && rm -f data/headscale/lib/db.sqlite*" >&2
        echo "    cp -a $HS_SNAP/db.sqlite* data/headscale/lib/" >&2
    fi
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
        # Перезапуск базы обрывает миграцию новой версии: она держит блокировки и
        # после остановки backend.
        echo "    cd $APP && docker compose stop backend db && docker compose up -d --no-deps --wait db" >&2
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

# ── подъем стека и откат ────────────────────────────────────────────────────
WHY=""
NOT_STARTED="backend не запущен"
# up -d возвращает 0, как только контейнеры созданы. Упавшая миграция при этом
# крутит backend в рестартах, а скрипт печатал «ГОТОВО». Ждем ответа /api/health
# (503 при мертвой БД - тоже провал), как install.sh и restore.sh. Контейнер,
# который не запущен или раз за разом падает, пять минут не ждем: это простой.
wait_backend() {
    local deadline id state
    deadline=$((SECONDS + 300))
    echo ">> жду готовности backend…"
    until backend_ok; do
        if [ "$SECONDS" -ge "$deadline" ]; then
            WHY="backend не ответил на /api/health за 5 минут"
            return 1
        fi
        id="$(service_ctr backend)"
        state="$([ -z "$id" ] || docker inspect -f '{{.State.Status}} {{.RestartCount}}' "$id" </dev/null 2>/dev/null || true)"
        case "$state" in
            ""|created*|exited*|dead*) WHY="$NOT_STARTED"; return 1 ;;
        esac
        if [[ "$state" =~ \ ([0-9]+)$ ]] && [ "${BASH_REMATCH[1]}" -ge 5 ]; then
            WHY="backend падает при запуске"
            return 1
        fi
        sleep 3
    done
}
# Остальные сервисы, которые работали до обновления, должны работать и после:
# frontend с битым конфигом или headscale, не принявший свою базу, /api/health не
# роняют. Три проверки подряд без единого рестарта: падающий контейнер между
# рестартами тоже «running».
required_services() {
    local known svc
    known=$'\n'"$(docker compose config --services </dev/null 2>/dev/null || true)"$'\n'
    for svc in $WAS_RUNNING; do
        if [ "$known" = $'\n\n' ] || [[ "$known" == *$'\n'"$svc"$'\n'* ]]; then echo "$svc"; fi
    done
}
wait_services() {
    local i svc now need missing="" count prev="" streak=0
    need="$(required_services)"
    for i in $(seq 1 30); do
        now=$'\n'"$(compose_running)"$'\n'
        missing=""
        for svc in $need; do
            [[ "$now" == *$'\n'"$svc"$'\n'* ]] || missing="$missing $svc"
        done
        count="$(service_restarts | grep -wF -e "$need" || true)"
        if [ -n "$missing" ]; then streak=0
        elif [ "$streak" -gt 0 ] && [ "$count" != "$prev" ]; then streak=1
        else streak=$((streak + 1)); fi
        prev="$count"
        [ "$streak" -lt 3 ] || return 0
        sleep 3
    done
    WHY="не работают сервисы:${missing:- запускаются и падают}"
    return 1
}
bring_up() {
    local rc=0 need
    docker compose up -d </dev/null || rc=$?
    # up -d сдается, если backend не стал healthy за свои две минуты, а долгая
    # миграция может еще идти: решает ожидание ниже, затем запуск доводится.
    if ! wait_backend; then
        # до backend очередь не дошла: базе или headscale не хватило времени
        [ "$rc" != 0 ] && [ "$WHY" = "$NOT_STARTED" ] || return 1
        sleep 10
        rc=0
        docker compose up -d </dev/null || rc=$?
        wait_backend || return 1
    fi
    if [ "$rc" != 0 ] && ! docker compose up -d </dev/null; then
        # Сервис, который не работал и до обновления (caddy при занятых 80/443), -
        # не повод отменять исправную версию: отдельно поднимаем те, что работали.
        need="$(required_services)"
        # shellcheck disable=SC2086  # список сервисов
        if [ -z "$need" ] || ! docker compose up -d $need </dev/null; then
            WHY="docker compose up -d завершился с ошибкой"
            return 1
        fi
        echo "   ! запустились не все сервисы (ошибка выше), но те, что работали до обновления," >&2
        echo "     поднялись. Проверьте: docker compose ps -a" >&2
    fi
    wait_services
}

# Дамп возвращаем одной транзакцией: если загрузка сорвется, база останется как
# была. Схему пересоздаем целиком - иначе остались бы таблицы новой миграции.
restore_db() {
    {
        printf '%s\n' 'BEGIN;' "SET lock_timeout = '60s';" 'DROP SCHEMA public CASCADE;' \
            'CREATE SCHEMA public AUTHORIZATION pg_database_owner;' \
            'GRANT USAGE ON SCHEMA public TO PUBLIC;' \
        && docker compose exec -T db pg_restore -f - < "$DUMP_DIR/$DUMP_FILE" \
        && echo 'COMMIT;'
    } | docker compose exec -T db sh -c \
        'PGPASSWORD="${POSTGRES_PASSWORD:-}"; export PGPASSWORD; exec psql -X -q -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-noderoost}" -d "${POSTGRES_DB:-noderoost}"' \
        >/dev/null
}
restore_headscale() {
    (
        # hs-apply.sh не должен перезапустить headscale посреди подмены базы
        if command -v flock >/dev/null 2>&1 && { exec 9>/run/noderoost-hs-apply.lock; } 2>/dev/null; then
            flock -w 180 9 || exit 1
        fi
        docker compose stop headscale </dev/null || exit 1
        rm -f -- "$HS_LIB/db.sqlite" "$HS_LIB/db.sqlite-wal" "$HS_LIB/db.sqlite-shm" || exit 1
        hs_files "$HS_SNAP" | while IFS= read -r f; do cp -a -- "$f" "$HS_LIB/" || exit 1; done
    )
}
# Шаги отката. STEP - где остановились, если что-то не вышло.
STEP=""
rollback() {
    local i
    if [ "$(sed -n 's/^COMPOSE_FILE=//p' .env | tail -1)" != "$CF_BEFORE" ] \
       && ! git cat-file -e "$ROLLBACK_REF:compose.ipv6.yml" 2>/dev/null; then
        # Сеть перевели на IPv6 в этом же обновлении, а прежняя версия о ней не
        # знает: compose не умеет пересоздать сеть под работающими контейнерами.
        STEP="возврат сети контейнеров"
        docker compose down </dev/null || return 1
        sed -i "s|^COMPOSE_FILE=.*|COMPOSE_FILE=$CF_BEFORE|" .env || return 1
    fi
    STEP="возврат кода"
    if ! published HEAD; then
        # свои коммиты админа поверх новой версии не теряем
        i="before-rollback-$(date -u +%Y%m%d-%H%M%S)"
        git branch "$i" HEAD || return 1
        echo "   ваши коммиты поверх новой версии сохранены в ветке $i"
    fi
    git reset -q --keep "$ROLLBACK_REF" || return 1
    STEP="возврат версии в .env"
    sed -i "s|^NODEROOST_VERSION=.*|NODEROOST_VERSION=$CUR|" .env || return 1
    export NODEROOST_VERSION="$CUR"
    STEP="остановка новой версии"
    docker compose stop frontend backend </dev/null || return 1

    STEP="возврат базы панели"
    if [ -n "$PG_FROM" ]; then
        # Прежний кластер перенос не менял. Новый создан этим же обновлением:
        # оставить его - следующее обновление приняло бы его за действующий.
        [ -n "$PG_TO" ] && [ "$PG_TO" != "$PG_FROM" ] && [ -s "data/postgres/$PG_FROM/docker/PG_VERSION" ] || return 1
        docker compose stop db </dev/null || return 1
        rm -rf -- "data/postgres/$PG_TO" || return 1
    fi
    if [ "$DB_KEPT" = 0 ] || ! docker tag "$DB_IMAGE-rollback" "$DB_IMAGE" </dev/null 2>/dev/null; then
        docker compose build db </dev/null || return 1
    fi
    docker compose up -d --no-deps db </dev/null || return 1
    for i in $(seq 1 60); do
        db_sh 'exec pg_isready -q -U "$U" -d "$D"' >/dev/null 2>&1 && break
        [ "$i" -lt 60 ] || return 1
        sleep 2
    done
    # Долгая миграция новой версии живет в базе и после остановки backend: держит
    # блокировки, и прежняя версия вставала на первом же запросе.
    db_sh 'exec psql -X -q -U "$U" -d "$D" -c "select pg_terminate_backend(pid) from pg_stat_activity where datname = current_database() and pid <> pg_backend_pid()"' \
        >/dev/null 2>&1 || true
    if [ -n "$ALEMBIC_REV" ] && [ "$(db_revision)" = "$ALEMBIC_REV" ]; then
        echo "   схема базы не менялась, данные остаются как есть"
    else
        [ -n "$DUMP_FILE" ] || return 1
        echo "   возвращаю базу панели из дампа перед обновлением (записанное после него пропадет)"
        restore_db || return 1
        [ -z "$ALEMBIC_REV" ] || [ "$(db_revision)" = "$ALEMBIC_REV" ] || return 1
    fi
    if [ "$HS_CHANGED" = 1 ]; then
        STEP="возврат базы headscale"
        echo "   возвращаю базу headscale из копии"
        restore_headscale || return 1
    fi
    STEP="запуск версии $CUR"
    bring_up || { STEP="$STEP ($WHY)"; return 1; }
}
# headscale остановлен ради копии, а новая версия до него не дошла: прежний
# контейнер на своей базе можно запустить, даже если остальное вернуть не вышло.
revive_headscale() {
    [ "$HS_STOPPED" = 0 ] || [ "$HS_CHANGED" = 1 ] || docker compose start headscale </dev/null
}
# SSH оборвался: писать больше некуда, а откат надо довести до конца.
lost_terminal() {
    trap '' HUP PIPE
    # umask только для журнала: с ним на весь откат git создавал бы файлы кода 0600,
    # и собранный из них образ не запускался.
    if own_dump_dir && ( umask 077; : >> "$DUMP_DIR/update-interrupted.log" ); then
        exec >> "$DUMP_DIR/update-interrupted.log" 2>&1
    else
        exec > /dev/null 2>&1
    fi
}
drop_kept_image() { [ "$DB_KEPT" = 0 ] || docker image rm "$DB_IMAGE-rollback" </dev/null >/dev/null 2>&1 || true; }
# Откуда обновляемся - для запуска после kill -9 или перезагрузки (RESUME выше).
save_state() {
    [ "$NEW" != "$CUR" ] && own_dump_dir || return 0
    ( umask 077
      printf '%s\n' "from=$CUR" "to=$NEW" "ref=$ROLLBACK_REF" "compose_file=$CF_BEFORE" \
          "running=$(printf '%s' "$WAS_RUNNING" | tr '\n' ' ')" "revision=$ALEMBIC_REV" "dump=$DUMP_FILE" \
          "backup=$BACKUP_FILE" "pg_from=$PG_FROM" "pg_to=$PG_TO" "headscale=$HS_SNAP" > "$STATE.tmp" ) \
        && mv -f -- "$STATE.tmp" "$STATE"
}
fail_update() {  # причина
    trap - ERR
    # прерванный на середине откат хуже любого из двух состояний
    trap '' INT TERM HUP PIPE
    set +e
    [ -z "${NODEROOST_UPDATE_WORKER:-}" ] || : > "$NODEROOST_UPDATE_WORKER"
    if [ -n "$HS_DIR" ] && [ -z "$HS_SNAP" ]; then rm -rf -- "$HS_DIR"; fi  # недописанная копия
    echo "$1 — обновление НЕ завершено." >&2
    docker compose logs --tail 30 backend </dev/null >&2
    if own_dump_dir; then
        ( umask 077; docker compose logs --no-color --tail 500 </dev/null > "$DUMP_DIR/failed-update.log" 2>&1 )
        echo "Журнал контейнеров новой версии: $DUMP_DIR/failed-update.log" >&2
    fi
    if [ -z "$NO_ROLLBACK" ] && [ "$HS_CHANGED" = 1 ] && [ -z "$HS_SNAP" ]; then
        NO_ROLLBACK="headscale сменил версию, а копии его базы нет"
    fi
    if [ -z "$NO_ROLLBACK" ] && [ -z "$PG_FROM" ] && [ -z "$DUMP_FILE" ] \
       && { [ -z "$ALEMBIC_REV" ] || [ "$(db_revision)" != "$ALEMBIC_REV" ]; }; then
        NO_ROLLBACK="схема базы изменилась, а дампа перед обновлением нет"
    fi
    if [ -n "$NO_ROLLBACK" ]; then
        echo "Автоматического отката не будет: $NO_ROLLBACK." >&2
        revive_headscale
        rollback_hint
        exit 1
    fi
    echo ">> возвращаю версию $CUR…"
    if rollback; then
        rm -f -- "$STATE"
        drop_kept_image
        echo "Обновление до $NEW отменено: панель снова работает на версии $CUR." >&2
        echo "Причина: $1." >&2
        exit 1
    fi
    echo "Автоматический откат не удался, шаг: $STEP." >&2
    revive_headscale
    rollback_hint
    exit 1
}

# Прерванное обновление возвращаем так же, как неудачное: иначе headscale остался
# бы остановленным, а повторный запуск счел бы версию уже новой.
save_state
UNTOUCHED=0
trap 'fail_update "Обновление прервано"' INT TERM
trap 'lost_terminal; fail_update "Соединение с терминалом потеряно"' HUP PIPE
if [ -n "$NEW" ] && [ "$NEW" != "$CUR" ]; then
    if grep -q '^NODEROOST_VERSION=' .env; then
        sed -i "s|^NODEROOST_VERSION=.*|NODEROOST_VERSION=$NEW|" .env
    else
        printf '\nNODEROOST_VERSION=%s\n' "$NEW" >> .env
    fi
fi
# С этого места .env уже на новой версии: сбой любой команды ниже - откат.
trap 'fail_update "Обновление прервано (строка $LINENO, код $?)"' ERR

# Копия базы headscale - с остановленного headscale. Уже подключенные ноды держат
# связь между собой и без него. Нужна и без автоматического отката: вернуться
# руками на прежнюю версию без нее нельзя.
if [ "$HS_NEW_IMAGE" = 1 ] && [ -z "$HS_SNAP" ] && [ -n "$(hs_files "$HS_LIB")" ]; then
    if own_dump_dir; then
        echo ">> headscale меняет версию — копия его базы…"
        # hs-apply.sh (правка DNS в панели) не должен запустить headscale посреди
        # копирования
        HS_LOCKED=0
        if command -v flock >/dev/null 2>&1 && ( umask 077; : >> /run/noderoost-hs-apply.lock ) 2>/dev/null \
           && exec 9>>/run/noderoost-hs-apply.lock; then
            flock -w 180 9
            HS_LOCKED=1
        fi
        HS_STOPPED=1
        docker compose stop headscale </dev/null
        # как и дампы, храним три последних
        find "$DUMP_DIR" -maxdepth 1 -type d -name 'headscale-db-*' -printf '%T@ %p\n' \
            | sort -rn | tail -n +3 | cut -d' ' -f2- \
            | while IFS= read -r old; do rm -rf -- "$old"; done
        HS_DIR="$DUMP_DIR/headscale-db-$(printf '%s' "${CUR:-unknown}" | tr -c 'A-Za-z0-9._-' '_')-$(date -u +%Y%m%d-%H%M%S)"
        mkdir -m 700 "$HS_DIR"
        hs_files "$HS_LIB" | while IFS= read -r f; do cp -a -- "$f" "$HS_DIR/" || exit 1; done
        HS_SNAP="$HS_DIR"
        save_state
        [ "$HS_LOCKED" = 0 ] || exec 9>&-
        echo "   копия: $HS_SNAP"
    else
        echo "   ! $DUMP_DIR - не каталог root: копии базы headscale не будет" >&2
    fi
fi

# IPv6 в сети контейнеров (compose.ipv6.yml): без него клиент по IPv6 виден
# панели как адрес шлюза Docker. Помощник сам решает, можно ли его включить, и
# при смене режима удаляет контейнеры панели и сеть - up -d ниже поднимет стек
# заново. Его сбой не повод бросать обновление: up -d все равно нужен.
echo ">> сеть контейнеров и IPv6…"
if ! bash ops/ipv6-net.sh; then
    echo "   ! переключить сеть не удалось — поднимаю стек как есть" >&2
fi

echo ">> поднимаю стек…"
HS_CHANGED=$HS_NEW_IMAGE
bring_up || fail_update "$WHY"
trap - INT TERM HUP PIPE
rm -f -- "$STATE"
drop_kept_image

# Панель новой версии работает. Помощники - после проверки: откату тогда нечего
# возвращать за пределами каталога панели, а их сбой не повод гасить рабочую панель.
trap 'echo "Панель обновлена и работает, но помощники на хосте не обновились (строка $LINENO)." >&2; echo "Устраните причину и запустите снова: sudo ops/update.sh" >&2; exit 1' ERR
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
    if "$@" > "$tmp" && chmod "${HELPER_MODE:-755}" "$tmp" && mv -f "$tmp" "$dst"; then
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
            HELPER_MODE=644 put_helper "/etc/systemd/system/$u.$ext" \
                sed "s|/app/noderoost|$APP|g; s|/opt/noderoost|$APP|g" "ops/$u.$ext"
        done
    done
    systemctl daemon-reload 2>/dev/null || true
    systemctl enable --now noderoost-hs-apply.path noderoost-hs-logs.path \
        >/dev/null 2>&1 || true
fi

echo ">> ГОТОВО. Проверьте: docker compose ps ; версия внизу страницы панели."
