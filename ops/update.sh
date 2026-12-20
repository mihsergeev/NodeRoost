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

NEW="$(sed -n 's/^NODEROOST_VERSION=\(.*\)/\1/p' .env.example | head -1)"
CUR="$(sed -n 's/^NODEROOST_VERSION=\(.*\)/\1/p' .env | head -1)"
if [ -n "$NEW" ] && [ "$NEW" != "$CUR" ]; then
    # Prepare the target images before changing the saved release in .env.
    export NODEROOST_VERSION="$NEW"
    echo ">> версия: $CUR → $NEW"
else
    echo ">> версия та же ($CUR) — обновляю на месте"
fi

# Без служебной provenance-аттестации повторная сборка из кэша дает тот же образ:
# с ней ID менялся при каждом запуске, и compose без нужды перезапускал Postgres.
# Локальные образы никуда не публикуются, аттестация им не нужна.
export BUILDX_NO_DEFAULT_ATTESTATIONS=1

# Готовые образы есть только у релизов. Если их нет (свой форк, промежуточный
# коммит) — собираем локально, чтобы обновление не упиралось в реестр.
# Тянем только образы панели. Headscale может стоять из локальной сборки
# (deploy/headscale, NODEROOST_HEADSCALE_IMAGE=local/...), которой в реестре нет:
# общий pull на ней падал, и скрипт пересобирал backend и frontend на месте поверх
# релизных образов. Недостающий образ headscale подтянет docker compose up.
#
# Собираем на месте ТОЛЬКО если реестр ответил, что такого образа нет. Раньше
# любой сбой pull (сеть, 429, DNS) молча вел к сборке релизных образов на
# сервере - долго, на однопроцессорной машине минутами, и уже не тот образ, что
# проверен и подписан в релизе. NODEROOST_UPDATE_BUILD=1 - собрать на месте
# явно, без реестра.
echo ">> тяну образы…"
PULL_ERR="$(mktemp)"
trap 'rm -f "$PULL_ERR"' EXIT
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

# Каталоги под ./data на установках до 0.20 созданы от root, а бэкенд теперь
# работает от uid 10001. Без этого шага панель поднимется, но писать бэкапы и
# править конфиг headscale не сможет - и скажет об этом только в логе.
echo ">> проверяю владельца каталогов данных…"
ops/data-owner.sh

if [ -n "$NEW" ] && [ "$NEW" != "$CUR" ]; then
    if grep -q '^NODEROOST_VERSION=' .env; then
        sed -i "s|^NODEROOST_VERSION=.*|NODEROOST_VERSION=$NEW|" .env
    else
        printf '\nNODEROOST_VERSION=%s\n' "$NEW" >> .env
    fi
fi

echo ">> поднимаю стек…"
docker compose up -d </dev/null

# Хостовые помощники живут ВНЕ каталога панели и сами не обновятся. Ставим их и
# тем, у кого их не было: на установках 0.1.x помощников не существовало, и после
# обновления панель писала «headscale перезапускается», хотя перезапускать его
# было некому — правка DNS ложилась в конфиг и не вступала в силу.
if mkdir -p /lib65/noderoost 2>/dev/null; then
    echo ">> ставлю/обновляю помощники в /lib65/noderoost…"
    sh ops/install-alert-helper.sh
    for f in hs-apply.sh hs-logs.sh; do
        sed "s|^APP_DIR=.*|APP_DIR=$APP|" "ops/$f" > "/lib65/noderoost/$f"
        chmod 755 "/lib65/noderoost/$f"
    done
    # Сторож ставим и тем, у кого его ещё не было: на установках старше 0.2.2 его
    # просто не существовало, а обновление — единственный момент, когда он там
    # появится.
    sed "s|^APP_ROOT=.*|APP_ROOT=\"\${NODEROOST_APP:-$APP}\"|" \
        ops/panel-watchdog.sh > /lib65/noderoost/panel-watchdog.sh
    chmod 755 /lib65/noderoost/panel-watchdog.sh
    if [ ! -f /etc/cron.d/noderoost-watchdog ]; then
        echo '*/5 * * * * root /lib65/noderoost/panel-watchdog.sh' \
            > /etc/cron.d/noderoost-watchdog
        chmod 644 /etc/cron.d/noderoost-watchdog
    fi
    # Выгрузка бекапов наружу: ставим только тем, у кого уже есть
    # реквизиты. Сам скрипт обновляем всегда: в нем правки релиза, а живет
    # он вне каталога панели и сам не обновится.
    if [ -r /lib65/noderoost/offsite.env ]; then
        sed "s|^APP_ROOT=.*|APP_ROOT=\"\${NODEROOST_APP:-$APP}\"|" \
            ops/backup-offsite.sh > /lib65/noderoost/backup-offsite.sh
        chmod 755 /lib65/noderoost/backup-offsite.sh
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
        PREV_DESC="$(git describe --tags --exact-match "$PREV_REF" 2>/dev/null || printf '%s' "$PREV_REF")"
        echo "Было: версия ${CUR:-?}${PREV_DESC:+, код $PREV_DESC}. Ручной откат:" >&2
        [ -z "$PREV_DESC" ] || echo "  git -C $APP checkout $PREV_DESC" >&2
        echo "  в $APP/.env: NODEROOST_VERSION=${CUR:-<прежняя>}, затем docker compose up -d" >&2
        echo "Если миграция базы успела пройти, старая версия с ней может не подняться -" >&2
        echo "тогда восстановление из бэкапа: sudo ops/restore.sh data/backups/<архив>" >&2
        exit 1
    fi
    sleep 3
done

echo ">> ГОТОВО. Проверьте: docker compose ps ; версия внизу страницы панели."
