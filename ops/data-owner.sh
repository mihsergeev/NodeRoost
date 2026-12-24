#!/bin/sh
# Выставляет владельца и права каталогов под ./data.
#
#   sudo ops/data-owner.sh
#
# Бэкенд в контейнере работает от uid 10001 (см. backend/Dockerfile) и пишет в
# ./data: бэкапы, конфиг headscale, зеркало пакетов, пульс и флаги для хостовых
# помощников. Скрипт вызывается из install.sh, update.sh и restore.sh, но его
# можно запустить и руками.
#
# Каталоги принадлежат root, а бэкенду дана группа 10001 с правом записи и
# sticky-бит. Так бэкенд создает и меняет свои файлы, но не может переименовать
# или удалить ни один каталог: ./data/headscale/config, ./data/postgres,
# ./data/tailscale-pkgs - источники монтирования в контейнеры, которые работают
# от root, и Docker при старте разрешает симлинк на месте каталога. Пока
# каталогами владел бэкенд, он мог подменить любой из них симлинком на каталог
# хоста и получить его в чужом контейнере, а root-помощники шли бы по этой
# ссылке. До 0.25.28 владельцем ./data, ./data/headscale и каталогов внутри был
# сам бэкенд.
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

# Симлинк, который создал не root, мог подложить только бэкенд (свои симлинки
# на другой диск админ делает от root - их не трогаем).
planted() { [ -L "$1" ] && [ "$(stat -c %u -- "$1")" != 0 ]; }

# Каталог, которым бэкенд пользуется: root:10001 с правом записи группе и
# sticky-битом. Родитель к этому моменту уже закреплен, поэтому после chown
# каталог не может быть подменен. Если подмена случилась до chown, chown -h
# сменил владельца самой ссылки - это и ловит повторная проверка.
own_dir() {
    if planted "$1"; then
        echo "$1 - чужой симлинк вместо каталога: проверьте, кто его подменил" >&2
        exit 1
    fi
    if [ -L "$1" ]; then
        echo "$1 - симлинк администратора: владельца и права его цели проверьте сами" >&2
        return 0
    fi
    [ -d "$1" ] || { echo "$1 - не каталог" >&2; exit 1; }
    chown -h "0:$UID_APP" "$1"
    if [ -L "$1" ] || [ ! -d "$1" ]; then
        drop_swapped "$1"
        exit 1
    fi
    chmod "$2" "$1"
}

# Ссылка, подложенная между проверкой и chown -h, после него принадлежит root, и
# при следующем запуске planted() здесь, в hs-apply.sh и restore.sh приняла бы ее
# за симлинк администратора. Удаляем саму ссылку (не цель): теперь она root-овая,
# и бэкенд в sticky-каталоге ее уже не тронет. Каталог создаст следующий запуск.
drop_swapped() {
    if [ -L "$1" ]; then
        rm -f -- "$1"
        echo "$1 подменен симлинком во время смены владельца - ссылка удалена, остановлено" >&2
    else
        echo "$1 подменен во время смены владельца - остановлено" >&2
    fi
}

# Каталог чужой службы (postgres, caddy, headscale/lib и run): владельца не
# меняем, кроме случая, когда это бэкенд - тогда каталог мог переименовать он.
keep_dir() {
    if planted "$1"; then
        echo "$1 - чужой симлинк вместо каталога: проверьте, кто его подменил" >&2
        exit 1
    fi
    [ ! -L "$1" ] || return 0
    [ -d "$1" ] || { echo "$1 - не каталог" >&2; exit 1; }
    if [ "$(stat -c %u -- "$1")" = "$UID_APP" ]; then
        chown -h 0 "$1"
        if [ -L "$1" ] || [ ! -d "$1" ]; then
            drop_swapped "$1"
            exit 1
        fi
        # Каталог, созданный бэкендом, бывает с правами 0777 или 0775: после смены
        # владельца на root запись группе и всем осталась бы, и бэкенд по-прежнему
        # переименовывал бы и подменял содержимое. Каталог уже root-овый, а
        # родитель закреплен выше - подменить его симлинком между проверкой и
        # chmod нельзя; проверка -L выше не дает chmod уйти по ссылке.
        chmod go-w "$1"
    fi
}

# Создаем недостающие каталоги от root до того, как имя займет бэкенд: в
# sticky-каталоге он не может трогать чужое, но может создать новое имя.
make_dir() { [ -e "$1" ] || [ -L "$1" ] || mkdir "$1" 2>/dev/null || true; }

# Файлы бэкенда внутри каталога - ему (-h: подмененный файл меняет владельца
# себе, а не цели ссылки; find сам по симлинкам не ходит).
#
# Только первый уровень. chown получает путь целиком и разбирает его заново:
# каталог глубже первого уровня принадлежит бэкенду, и между обходом find и
# chown бэкенд мог подменить его симлинком - тогда root сменил бы владельца
# файла хоста (data/backups/x/sudoers при x -> /etc). На первом уровне все
# промежуточные каталоги - root-овые из own_dir выше, подменить их нельзя.
# Вложенных каталогов бэкенд и не создает: бэкапы, конфиг headscale и зеркало
# пакетов - плоские.
own_files() { find "$1" -mindepth 1 -maxdepth 1 -exec chown -h "$UID_APP:$UID_APP" {} +; }

own_dir data 1775
for d in headscale backups tailscale-pkgs postgres caddy; do make_dir "data/$d"; done
own_dir data/headscale 1775
for d in config lib run; do make_dir "data/headscale/$d"; done
own_dir data/headscale/config 1775
own_dir data/backups 1770
own_dir data/tailscale-pkgs 1775
keep_dir data/postgres
# postgres в контейнере работает не от root и должен пройти в каталог. С umask
# 027/077 установщик до 0.39 создавал его закрытым, и база не поднималась.
if [ ! -L data/postgres ] && [ "$(stat -c %u data/postgres)" = 0 ]; then
    chmod go+x data/postgres
fi
keep_dir data/caddy
for d in data config; do make_dir "data/caddy/$d"; done
keep_dir data/caddy/data
keep_dir data/caddy/config
keep_dir data/headscale/lib
keep_dir data/headscale/run

# пульс, флаги выгрузки логов и перезапуска headscale
find data data/headscale -mindepth 1 -maxdepth 1 -type f -exec chown -h "$UID_APP:$UID_APP" {} +
for d in data/headscale/config data/backups data/tailscale-pkgs; do
    [ -L "$d" ] || own_files "$d"
done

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
if [ -d data/headscale/lib ] && [ ! -L data/headscale/lib ]; then
    chgrp -R -P "$UID_APP" data/headscale/lib
    find data/headscale/lib \( -type f -o -type d \) -exec chmod g+rX {} +
    chmod g-w,o-rwx data/headscale/lib
    find data/headscale/lib -type f -exec chmod g-w,o-rwx {} +
fi

echo "./data: каталоги root с группой $UID_APP и sticky-битом, файлы панели - $UID_APP
(postgres и caddy не тронуты, headscale/lib остался за headscale и открыт панели
только на чтение)"
