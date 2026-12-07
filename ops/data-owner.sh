#!/bin/sh
# Выставляет владельца каталогов, в которые пишет бэкенд панели.
#
#   sudo ops/data-owner.sh
#
# Бэкенд в контейнере работает от uid 10001 (см. backend/Dockerfile), а каталоги
# под ./data на установках до 0.20 созданы от root. После обновления панель
# молча теряет право писать: бэкапы не создаются, правка DNS не ложится в
# config.yaml, зеркало пакетов не качается. Скрипт вызывается из install.sh и
# update.sh, но его можно запустить и руками.
#
# Рекурсивно по всему ./data ходить НЕЛЬЗЯ: там же data/postgres, data/caddy и
# data/headscale/lib - у этих служб свои uid внутри их образов, и смена
# владельца их ломает (postgres просто не стартует). Поэтому берем ровно те
# пути, куда пишет бэкенд.
set -eu

cd "$(dirname "$0")/.."
[ -f compose.yml ] || { echo "Это не каталог установки NodeRoost: $(pwd)" >&2; exit 1; }
[ -d data ] || { echo "Каталога ./data нет - сначала установка (ops/install.sh)" >&2; exit 1; }

UID_APP=10001

if [ "$(id -u)" != "0" ]; then
    echo "Нужен root: sudo ops/data-owner.sh" >&2
    exit 1
fi

# data/ и data/headscale принадлежат бэкенду, и он может подменить вложенный
# каталог симлинком. chown по такому пути отдал бы ему чужой каталог хоста, а
# Docker смонтировал бы в контейнер цель симлинка. Поэтому каталоги, которые
# служат источниками монтирования или которые мы трогаем, обязаны быть
# настоящими каталогами, иначе останавливаемся (это и остановит update.sh).
# Симлинк, который создал не root, мог подложить только бэкенд (свои
# симлинки на другой диск админ делает от root - их не трогаем).
planted() { [ -L "$1" ] && [ "$(stat -c %u -- "$1")" != 0 ]; }
for d in data data/headscale data/headscale/config data/headscale/lib \
         data/headscale/run data/backups data/tailscale-pkgs data/postgres \
         data/caddy data/caddy/data data/caddy/config; do
    if planted "$d"; then
        echo "$d - чужой симлинк вместо каталога: проверьте, кто его подменил" >&2
        exit 1
    fi
done

# сам каталог данных и файлы прямо в нем (heartbeat, флаги выгрузки логов);
# -h: симлинк, подложенный между find и chown, меняет владельца себе, а не цели
# Проверка выше и действия ниже разнесены во времени, а бэкенд может подменить
# каталог в любой момент, поэтому и сами действия не идут по симлинкам: chown -h,
# а chmod (у него нет -h) - только если путь не симлинк.
chown -h "$UID_APP:$UID_APP" data
find data -maxdepth 1 -type f -exec chown -h "$UID_APP:$UID_APP" {} +

# каталоги целиком (chown -R по умолчанию не ходит по симлинкам)
for d in data/backups data/tailscale-pkgs data/headscale/config; do
    [ -d "$d" ] || continue
    chown -R -P "$UID_APP:$UID_APP" "$d"
done

# родительский каталог headscale: в него ложится флаг .restart-request, но
# lib/ и run/ внутри принадлежат самому headscale - рекурсию не включаем
[ -d data/headscale ] && chown -h "$UID_APP:$UID_APP" data/headscale

# бэкапы содержат приватные ключи узла и дамп базы - только владельцу
[ -L data/backups ] || chmod 700 data/backups 2>/dev/null || true

# База нод headscale и его приватные ключи. Бэкенд их ЧИТАЕТ
# (смонтировано :ro): оттуда берутся host_info для карточек нод и копия
# для бэкапа. headscale пишет туда от root с umask 077, и после перехода
# бэкенда на uid 10001 автобэкап падал с Permission denied.
#
# Владельца НЕ меняем - пишет сам headscale. Отдаем доступ ровно одной
# группе и только на чтение. На -wal и -shm разовой правки достаточно:
# sqlite создает их с правами самого файла базы, а не по umask процесса
# (проверено на живом headscale: после рестарта новые -wal и -shm пришли с 640
# и тем же владельцем и группой).
if [ -d data/headscale/lib ]; then
    chgrp -R -P "$UID_APP" data/headscale/lib
    find data/headscale/lib \( -type f -o -type d \) -exec chmod g+rX {} +
    [ -L data/headscale/lib ] || chmod g-w,o-rwx data/headscale/lib
    find data/headscale/lib -type f -exec chmod g-w,o-rwx {} +
fi

echo "владелец ./data и каталогов панели: $UID_APP (postgres и caddy не тронуты,
headscale/lib остался за headscale и открыт панели только на чтение)"
