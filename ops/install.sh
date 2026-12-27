#!/usr/bin/env bash
# Установка NodeRoost на чистый сервер: Docker, панель, headscale и Caddy
# с автоматическим TLS. Скрипт идемпотентный — повторный запуск не ломает
# существующую установку (секреты и данные не перегенерируются).
#
#   curl -fsSL https://raw.githubusercontent.com/mihsergeev/NodeRoost/main/ops/install.sh \
#     | sudo bash -s -- --panel-domain panel.example.com --hs-domain hs.example.com
#
# Полный список параметров: --help.
# ВАЖНО про stdin: скрипт запускают как `curl … | sudo bash`, то есть bash читает
# САМ СЕБЯ со стандартного ввода. Любая команда внутри, которая тоже читает stdin
# (docker compose, apt-get, git), сожрёт остаток скрипта — и он оборвётся на
# середине без единого сообщения. Поэтому таким командам явно даём </dev/null.
# Все дальше - один блок: bash разбирает его целиком и только потом выполняет,
# поэтому оборванное скачивание не выполнится наполовину.
{
set -euo pipefail
# С umask 027/077 у администратора каталоги данных создавались закрытыми для
# пользователей контейнеров, и база не поднималась. Секреты ниже пишем со своим.
umask 022

REPO_URL="https://github.com/mihsergeev/NodeRoost.git"
RAW_URL="https://raw.githubusercontent.com/mihsergeev/NodeRoost/main"
DIR=""
PANEL_DOMAIN=""
HS_DOMAIN=""
# No default on purpose: the panel is the control plane of the whole network, and
# an installer that opens it to the internet by itself defeats the fail-closed
# check the panel does on an empty value. Either --allow-ips or --open-to-world
# has to be spelled out.
ALLOW_IPS=""
OPEN_WORLD=0
VERSION=""
BUILD=0
UFW=0
PUBLIC_IP=""

say()  { printf '\033[36m==>\033[0m %s\n' "$*"; }
ok()   { printf '\033[32m  ok\033[0m %s\n' "$*"; }
warn() { printf '\033[33m  ! \033[0m %s\n' "$*" >&2; }
die()  { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<'EOF'
Install NodeRoost.

Required:
  --panel-domain DOMAIN  the name you will open the panel at
  --hs-domain DOMAIN     the control server's name; nodes remember it, changing it later is costly
  --allow-ips "LIST"     space-separated addresses allowed into the panel,
                         e.g. "203.0.113.10 198.51.100.0/24" (your own address:
                         curl -s https://ifconfig.me). Nodes are not affected:
                         the control server stays reachable from anywhere

Optional:
  --open-to-world        let anyone reach the panel's login page instead of
                         --allow-ips. Only the password stands between the
                         internet and the control plane - avoid it
  --dir PATH             where to install (default /opt/noderoost, or the panel this
                         script lies in when you run its own ops/install.sh)
  --version TAG          image version (default: latest release)
  --build                build images from source instead of pulling
  --ufw                  configure the firewall: allow only SSH (the ports sshd
                         listens on), 80, 443, 3478/udp
  --public-ip ADDRESS    public address for the embedded DERP
                         (detected automatically by default)

Example:
  install.sh --panel-domain panel.example.com --hs-domain hs.example.com \
             --allow-ips "203.0.113.10 198.51.100.0/24" --ufw
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --panel-domain) PANEL_DOMAIN="${2:-}"; shift 2 ;;
        --hs-domain)    HS_DOMAIN="${2:-}"; shift 2 ;;
        --allow-ips)    ALLOW_IPS="${2:-}"; shift 2 ;;
        --open-to-world) OPEN_WORLD=1; shift ;;
        --dir)          DIR="${2:-}"; shift 2 ;;
        --version)      VERSION="${2:-}"; shift 2 ;;
        --public-ip)    PUBLIC_IP="${2:-}"; shift 2 ;;
        --build)        BUILD=1; shift ;;
        --ufw)          UFW=1; shift ;;
        -h|--help)      usage; exit 0 ;;
        *)              die "unknown option: $1 (try --help)" ;;
    esac
done

[ "$(id -u)" -eq 0 ] || die "root required: run with sudo"
# Скрипт готовой панели, запущенный из другого каталога, заводил рядом вторую, пустую,
# и ее контейнеры вставали на место рабочих: имя проекта у compose одно.
if [ -z "$DIR" ]; then
    DIR=/opt/noderoost
    SELF="${BASH_SOURCE[0]:-}"
    if [ -f "$SELF" ]; then
        SELF="$(cd "$(dirname "$SELF")/.." && pwd -P)"
        if [ -f "$SELF/compose.yml" ] && [ -f "$SELF/.env" ]; then DIR="$SELF"; fi
    fi
fi
# Свой каталог вместо предсказуемых имён в общем /tmp: установщик идёт под root.
NRTMP="$(mktemp -d)"
NRLOG="$NRTMP/docker.log"
trap 'rm -rf "$NRTMP"' EXIT
# Без exit установка после Ctrl+C шла дальше: ставила Docker из пакетов вместо прерванного.
trap 'exit 130' INT
trap 'exit 143' TERM
[ -n "$PANEL_DOMAIN" ] || { usage; die "--panel-domain is missing"; }
[ -n "$HS_DOMAIN" ] || { usage; die "--hs-domain is missing"; }
[ "$PANEL_DOMAIN" != "$HS_DOMAIN" ] || die "the panel and the control server need different domains"
if [ "$OPEN_WORLD" -eq 1 ]; then
    [ -z "$ALLOW_IPS" ] || die "--allow-ips and --open-to-world are mutually exclusive"
    ALLOW_IPS="0.0.0.0/0 ::/0"
    warn "the panel will accept logins from anywhere: only the password protects the control plane"
    warn "once you know your address, set NODEROOST_ALLOW_IPS in $DIR/.env and run: docker compose up -d"
elif [ -z "$ALLOW_IPS" ]; then
    usage
    die "--allow-ips is missing (or pass --open-to-world to let anyone reach the login page)"
fi

# Значения ниже уходят в sed (.env, конфиг headscale) и в .env, который читают
# compose и Caddy. Символ | или & ломал замену в sed, перевод строки дописывал
# в .env лишнюю переменную. Проверяем формат до первого изменения на сервере.
is_ipv4() {
    local IFS=. o
    # без ведущих нулей: Caddy (Go) такие адреса не разбирает
    [[ "$1" =~ ^(0|[1-9][0-9]{0,2})(\.(0|[1-9][0-9]{0,2})){3}$ ]] || return 1
    for o in $1; do [ "$((10#$o))" -le 255 ] || return 1; done
}
is_ipv6() { [[ "$1" =~ ^[0-9A-Fa-f:.]+$ && "$1" == *:*:* ]]; }
is_domain() {
    [[ "$1" =~ ^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$ ]] \
        && [ "${#1}" -le 253 ]
}
is_domain "$PANEL_DOMAIN" || die "--panel-domain is not a domain name: $PANEL_DOMAIN"
is_domain "$HS_DOMAIN" || die "--hs-domain is not a domain name: $HS_DOMAIN"
# Caddy (remote_ip) ждет список через пробел: запятые тоже принимаем и меняем на пробелы.
ALLOW_IPS="$(printf '%s' "$ALLOW_IPS" | tr ',\t\r\n' '    ' | tr -s ' ' | sed 's/^ //; s/ $//')"
[ -n "$ALLOW_IPS" ] || die "--allow-ips is empty"
for a in $ALLOW_IPS; do
    ip="${a%/*}"
    if [ "$a" = private_ranges ]; then
        # Это и адреса самого Docker: контейнеры этого сервера и клиенты по IPv6,
        # если Docker не сохранит их адрес (см. compose.ipv6.yml), пройдут список.
        warn "private_ranges also matches Docker's own addresses: other containers on this"
        warn "server pass the list, and so does every IPv6 client if the container network"
        warn "has no IPv6. List your LAN subnets instead, e.g. 192.168.1.0/24"
        continue
    elif is_ipv4 "$ip"; then
        max=32
    elif is_ipv6 "$ip"; then
        max=128
    else
        die "--allow-ips: not an IP address or CIDR: $a"
    fi
    if [ "$ip" != "$a" ]; then
        bits="${a#*/}"
        if ! [[ "$bits" =~ ^[0-9]{1,3}$ ]] || [ "$((10#$bits))" -gt "$max" ]; then
            die "--allow-ips: bad prefix length in $a"
        fi
    fi
done
if [ -n "$PUBLIC_IP" ]; then
    is_ipv4 "$PUBLIC_IP" || is_ipv6 "$PUBLIC_IP" || die "--public-ip is not an IP address: $PUBLIC_IP"
fi
# Каталог уходит в sed (помощники, systemd-юниты) и в пути юнитов, версия - в
# .env и в тег образа. Символы | & \ и перевод строки ломали замену, пробел -
# пути в юнитах systemd. Только абсолютный путь из обычных символов.
DIR="${DIR%/}"
[[ "$DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] && [[ "/$DIR/" != */../* ]] \
    || die "--dir must be an absolute path of letters, digits and . _ - / (got: ${DIR:-empty})"
# Тег образа: формат тега Docker, ведущее «v» от имени тега git снимаем.
is_version() { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; }
if [ -n "$VERSION" ]; then
    VERSION="${VERSION#v}"
    is_version "$VERSION" || die "--version is not a release tag: $VERSION"
fi

if [ ! -f "$DIR/.env" ] && command -v docker >/dev/null 2>&1; then
    for c in $(docker ps -aq --filter label=com.docker.compose.project="$(basename "$DIR" | tr A-Z a-z)" 2>/dev/null </dev/null || true); do
        OTHER="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$c" 2>/dev/null </dev/null || true)"
        if [ -n "$OTHER" ] && [ "$OTHER" != "$DIR" ] && [ -f "$OTHER/.env" ]; then
            die "a panel is already installed in $OTHER - add --dir $OTHER (a second one in $DIR would replace its containers)"
        fi
    done
fi

# ── 1. Docker ─────────────────────────────────────────────────────────────
if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    ok "Docker already installed"
else
    say "Installing Docker"
    if command -v curl >/dev/null 2>&1; then :; else apt-get update -qq </dev/null && apt-get install -y -qq curl </dev/null; fi
    # Официальный установщик знает не про каждый свежий релиз дистрибутива —
    # тогда откатываемся на пакеты самого дистрибутива.
    # Скачиваем в файл: в «curl | sh </dev/null» перенаправление перекрывало трубу,
    # sh получал пустой ввод, и установщик не запускался никогда.
    if ! { curl -fsSL https://get.docker.com -o "$NRTMP/get-docker.sh" \
           && sh "$NRTMP/get-docker.sh" >"$NRLOG" 2>&1 </dev/null; }; then
        warn "get.docker.com failed, falling back to the distro packages"
        apt-get update -qq </dev/null
        # Compose v2: в Ubuntu docker-compose-v2, в Debian (с 13) docker-compose
        COMPOSE_PKG=docker-compose-v2
        apt-cache show "$COMPOSE_PKG" >/dev/null 2>&1 </dev/null || COMPOSE_PKG=docker-compose
        apt-get install -y -qq docker.io "$COMPOSE_PKG" </dev/null || {
            # Лог живёт во временном каталоге и уйдёт вместе с ним, поэтому
            # показываем хвост прямо здесь: иначе причина отказа теряется.
            tail -n 20 "$NRLOG" >&2 2>/dev/null || true
            die "could not install Docker (the installer output is above)"
        }
    fi
    systemctl enable --now docker >/dev/null 2>&1 || true
    docker compose version >/dev/null 2>&1 || die "docker compose is missing after install"
    ok "Docker ready"
fi

# Рядом с идущим обновлением или восстановлением установка меняла бы те же файлы и
# контейнеры (замок из ops/update.sh).
if [ -d "$DIR" ] && command -v flock >/dev/null 2>&1; then
    LOCK="/run/noderoost-update-$(printf '%s' "$(cd "$DIR" && pwd -P)" | cksum | cut -d' ' -f1).lock"
    if ( umask 077; : >> "$LOCK" ) 2>/dev/null && exec 8>>"$LOCK"; then
        flock -n 8 || die "an update or a restore of this panel is still running - wait for it to finish"
    fi
fi

# ── 2. Исходники ──────────────────────────────────────────────────────────
if [ -d "$DIR/.git" ]; then
    say "Updating $DIR"
    # reset --hard затирал локальные правки без вопросов, а там может лежать
    # свой Caddyfile или патч. Останавливаемся и говорим прямо - как update.sh.
    GIT_RC=0
    GIT_ERR="$(git -C "$DIR" diff --quiet HEAD </dev/null 2>&1)" || GIT_RC=$?
    [ "$GIT_RC" != 1 ] \
        || die "uncommitted changes in $DIR - check 'git status', keep or drop them, then run again"
    [ "$GIT_RC" = 0 ] || die "git could not check $DIR: $GIT_ERR"
    # История могла быть обрезана прежним установщиком - ops/update.sh на ней падает.
    SHALLOW=""
    [ "$(git -C "$DIR" rev-parse --is-shallow-repository </dev/null)" != true ] || SHALLOW=--unshallow
    git -C "$DIR" fetch $SHALLOW --tags --force -q origin main </dev/null \
        || die "could not fetch from $REPO_URL"
else
    say "Fetching NodeRoost into $DIR"
    command -v git >/dev/null 2>&1 || { apt-get update -qq </dev/null; apt-get install -y -qq git </dev/null; }
    # Без --depth: в обрезанной истории новый тег не связан со старым, и
    # обновление отказывало («refusing to merge unrelated histories»).
    # Клонируем рядом и переименовываем: убитый на полпути клон оставлял каталог, на
    # котором повторный запуск отказывал. Каталог, созданный заранее (или точка
    # монтирования), - как раньше, на месте.
    if [ -e "$DIR" ]; then
        git clone "$REPO_URL" "$DIR" -q </dev/null
    else
        git clone "$REPO_URL" "$DIR.clone-$$" -q </dev/null
        mv -T -- "$DIR.clone-$$" "$DIR"
    fi
fi
cd "$DIR"

# Самый свежий тег стабильного релиза. На GitHub Releases не ориентируемся:
# выпуск помечается тегом, объект Release при этом не создаётся, и запрос к
# releases/latest молча возвращал пусто, отправляя установку в долгую сборку из
# исходников на однопроцессорной машине. Фильтр тот же, что в update.sh:
# предварительный тег вида v1.2.3-rc1 sort -V ставил выше v1.2.3, и установка
# уезжала на непроверенную сборку.
LATEST="$(git tag -l 'v[0-9]*' | awk '/^v[0-9]+\.[0-9]+\.[0-9]+$/ { sub(/^v/, ""); print }' | sort -V | tail -1)"
# Повторный запуск на готовой панели нужен, чтобы поменять домены и список
# адресов или починить установку - не чтобы сменить версию. Раньше он молча
# переводил панель на свежий релиз: миграции базы без бэкапа и дампа, которые
# делает ops/update.sh, и без пути назад. Теперь версия остается прежней.
CUR_VERSION=""
if [ -f .env ]; then
    CUR_VERSION="$(sed -n 's/^NODEROOST_VERSION=//p' .env | tail -1 | tr -d "\r\"' ")"
    is_version "$CUR_VERSION" || CUR_VERSION=""
fi
if [ -n "$CUR_VERSION" ]; then
    if [ -z "$VERSION" ]; then
        VERSION="$CUR_VERSION"
        ok "existing installation: staying on $VERSION"
        # установка без релиза собиралась из исходников - и чинится так же
        [ "$VERSION" != 0.0.0-local ] || BUILD=1
    elif [ "$VERSION" != "$CUR_VERSION" ]; then
        die "this panel runs $CUR_VERSION - change the version with: sudo $DIR/ops/update.sh (it backs up the panel and the database first)"
    fi
    if [ -n "$LATEST" ] && [ "$LATEST" != "$VERSION" ] \
       && [ "$(printf '%s\n%s\n' "$VERSION" "$LATEST" | sort -V | tail -1)" = "$LATEST" ]; then
        warn "release $LATEST is available - update with: sudo $DIR/ops/update.sh"
    fi
elif [ -z "$VERSION" ]; then
    VERSION="$LATEST"
    [ -n "$VERSION" ] || VERSION="$(sed -n 's/^NODEROOST_VERSION=\(.*\)/\1/p' .env.example | head -1)"
    [ -n "$VERSION" ] || { VERSION="0.0.0-local"; BUILD=1; warn "no version found - building from source"; }
    is_version "$VERSION" || die "unexpected release tag in the repository: $VERSION"
fi

# Работаем с ТЕГА релиза, а не с вершины main: на main лежат коммиты
# между релизами, образов для них в реестре нет, а compose.yml и скрипты
# оказывались новее того, что выкатывалось образом.
# Свои коммиты (правленый Caddyfile) остаются: переход на тег молча убирал их из каталога.
if [ -f .env ] && [ -n "$(git rev-list -n 1 HEAD --not --tags --remotes=origin 2>/dev/null </dev/null)" ]; then
    warn "$DIR has commits of your own - staying on them, not on v$VERSION"
elif git rev-parse -q --verify "refs/tags/v$VERSION" >/dev/null 2>&1; then
    git -c advice.detachedHead=false checkout -q "v$VERSION" </dev/null \
        || die "could not check out v$VERSION"
    ok "sources at v$VERSION"
else
    warn "tag v$VERSION not found - using the current checkout"
fi

# Панель старее установщика: без этих файлов он обрывался на середине, уже поменяв .env.
for f in ops/data-owner.sh ops/ipv6-net.sh ops/install-alert-helper.sh; do
    [ -f "$f" ] || die "v$VERSION is too old for this installer (no $f). An existing panel: run sudo $DIR/ops/update.sh first. A new one: pass a newer --version"
done

# ── 3. Конфигурация ───────────────────────────────────────────────────────
mkdir -p data/postgres data/headscale/config data/headscale/lib data/headscale/run \
         data/caddy/data data/caddy/config data/tailscale-pkgs data/backups
[ -L data/backups ] || chmod 700 data/backups

PUBLIC_IP_GIVEN="$PUBLIC_IP"
if [ -z "$PUBLIC_IP" ]; then
    PUBLIC_IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)"
    # Ответ внешнего сервиса идет в sed и .env: принимаем только адрес IPv4
    # (api.ipify.org отдает IPv4, и он ложится в поле ipv4 у DERP).
    if [ -n "$PUBLIC_IP" ] && ! is_ipv4 "$PUBLIC_IP"; then
        warn "api.ipify.org returned something that is not an IPv4 address - ignoring it"
        PUBLIC_IP=""
    fi
    # || true внутри: без маршрута ip завершается ошибкой, и под pipefail само
    # присваивание обрывало скрипт молча, без подсказки про --public-ip ниже.
    [ -n "$PUBLIC_IP" ] || PUBLIC_IP="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.*src \([0-9.]*\).*/\1/p' || true)"
fi
[ -n "$PUBLIC_IP" ] || die "could not detect the public IP, pass --public-ip"
is_ipv4 "$PUBLIC_IP" || is_ipv6 "$PUBLIC_IP" || die "could not detect the public IP, pass --public-ip"

# Адрес DERP в config.yaml headscale: поле по виду адреса, иначе IPv6 оказался
# бы в ipv4.
DERP_KEY=ipv4
is_ipv4 "$PUBLIC_IP" || DERP_KEY=ipv6
HS_CONF=data/headscale/config/config.yaml
# Меняем строку своего вида. Чужую переделываем, только если своей нет: из пары
# ipv4 + ipv6 получались две одинаковые, и headscale не читал конфиг.
derp_set() {
    local from="$DERP_KEY"
    grep -q "^ *$DERP_KEY:" "$1" || from='ipv[46]'
    sed -i "s|^\( *\)$from: *[\"']\{0,1\}[0-9a-fA-F.:]*[\"']\{0,1\}|\1$DERP_KEY: $PUBLIC_IP|" "$1"
}
# Файл, а не переменная: если запуск оборвется после правки config.yaml, headscale
# перезапустит следующий. Лежит не в data/: туда пишет бэкенд, и на месте файла он
# мог оставить ссылку на любой файл хоста - запись от root обрезала бы его.
HS_RESTART=.git/noderoost-headscale-restart
# config.yaml тоже в каталоге бэкенда. Читаем его один раз и не идя по ссылке,
# правим копию там, куда бэкенду хода нет, а на место кладем переименованием:
# иначе правка от root переносила бы в конфиг содержимое чужого файла хоста.
HS_WORK=""
hs_take() {
    [ ! -L "$HS_CONF" ] || die "$DIR/$HS_CONF is a symlink, a regular file is expected: find out who replaced it"
    [ -f "$HS_CONF" ] || return 0
    HS_WORK="$(mktemp .git/noderoost-hs.XXXXXX)"
    timeout 10 dd if="$HS_CONF" of="$HS_WORK" iflag=nofollow status=none \
        || die "could not read $DIR/$HS_CONF"
    HS_OLD="$(cat "$HS_WORK")"
}
hs_put() {
    [ -n "$HS_WORK" ] || return 0
    if [ "$(cat "$HS_WORK")" != "$HS_OLD" ]; then
        chown -h --reference="$HS_CONF" "$HS_WORK" 2>/dev/null || true
        mv -fT "$HS_WORK" "$HS_CONF"
    fi
    rm -f "$HS_WORK"
}

env_get() { sed -n "s/^$1=//p" .env | tail -1 | tr -d "\r\"'"; }
env_set() {  # ключ, значение: заменить строку или дописать недостающую
    if grep -q "^$1=" .env; then
        sed -i "s|^$1=.*|$1=$2|" .env
    else
        printf '\n%s=%s\n' "$1" "$2" >> .env
    fi
}
# Список старых имен: добавить $2, убрать оба нынешних имени (Caddy не принимает
# один адрес дважды, в том числе когда имена панели и control-сервера поменяли местами).
env_aliases() {
    local a out=""
    for a in $(env_get "$1") $2; do
        [ "$a" != "$PANEL_DOMAIN" ] && [ "$a" != "$HS_DOMAIN" ] || continue
        case "$a" in *.example.com) continue ;; esac   # заглушка из .env.example
        case " $out " in *" $a "*) continue ;; esac
        out="${out:+$out }$a"
    done
    env_set "$1" "$out"
}

NEW_ENV=0
if [ -f .env ]; then
    ok ".env already exists — secrets left untouched"
    # Права чиним и существующему файлу: установки, сделанные раньше, держали
    # секрет подписи токенов и пароли базы в файле, читаемом всей машиной.
    chmod 600 .env
    # Домены и список адресов обновляем: ради них скрипт и запускают повторно.
    # Вместе с ними - все, что из них выведено: ссылка на панель в алертах и
    # server_url headscale. Раньше они оставались прежними, а старое имя
    # control-сервера переставало отвечать, и подключенные ноды теряли его.
    OLD_DOMAIN="$(env_get NODEROOST_DOMAIN)"
    OLD_HS="$(env_get NODEROOST_HS_DOMAIN)"
    if [ "$(env_get NODEROOST_PANEL_URL)" = "https://$OLD_DOMAIN" ]; then
        env_set NODEROOST_PANEL_URL "https://$PANEL_DOMAIN"
    fi
    env_aliases NODEROOST_DOMAIN_ALIASES ""
    # Имя из server_url, а не только из .env: прошлая версия скрипта меняла .env,
    # а конфиг headscale - нет.
    CONF_HS=""
    hs_take
    [ -z "$HS_WORK" ] || CONF_HS="$(sed -n "s|^server_url: *[\"']\{0,1\}https://\([A-Za-z0-9.-]*\)/\{0,1\}[\"']\{0,1\} *\$|\1|p" "$HS_WORK" | head -1)"
    env_aliases NODEROOST_HS_DOMAIN_ALIASES "$OLD_HS $CONF_HS"
    if [ -n "$HS_WORK" ] && [ "$CONF_HS" != "$HS_DOMAIN" ]; then
        if [ -n "$CONF_HS" ]; then
            : > "$HS_RESTART"
            sed -i "s|^server_url:.*|server_url: https://$HS_DOMAIN|" "$HS_WORK"
            ok "server_url = https://$HS_DOMAIN"
            if [ "$CONF_HS" = "$PANEL_DOMAIN" ]; then
                warn "$CONF_HS is the panel now: nodes that joined through it lose the control server,"
                warn "connect them again from the panel"
            else
                warn "nodes that joined through $CONF_HS keep using that name: leave its DNS record"
                warn "pointing here until every node has moved (NODEROOST_HS_DOMAIN_ALIASES in .env)"
            fi
        else
            warn "server_url in $DIR/$HS_CONF is not a plain https:// name - set it to https://$HS_DOMAIN yourself"
        fi
    fi
    if [ -n "$PUBLIC_IP_GIVEN" ]; then
        env_set NODEROOST_PANEL_IP "$PUBLIC_IP"
        if [ -n "$HS_WORK" ] && ! grep -q "^ *$DERP_KEY: *[\"']\{0,1\}$PUBLIC_IP[\"']\{0,1\} *\(#.*\)\{0,1\}\$" "$HS_WORK"; then
            : > "$HS_RESTART"
            derp_set "$HS_WORK"
            ok "DERP on $PUBLIC_IP"
        fi
    fi
    hs_put
    sed -i "s|^NODEROOST_DOMAIN=.*|NODEROOST_DOMAIN=$PANEL_DOMAIN|;
            s|^NODEROOST_HS_DOMAIN=.*|NODEROOST_HS_DOMAIN=$HS_DOMAIN|;
            s|^NODEROOST_ALLOW_IPS=.*|NODEROOST_ALLOW_IPS=$ALLOW_IPS|;
            s|^NODEROOST_VERSION=.*|NODEROOST_VERSION=$VERSION|" .env
else
    say "Writing .env (random passwords)"
    # umask ДО записи: иначе между созданием файла и chmod ниже остаётся окно,
    # в котором секрет подписи токенов и пароль базы лежат с правами 0644.
    umask 077
    ADMIN_PASSWORD="$(openssl rand -base64 18 | tr -d '/+=' | cut -c1-20)"
    # Рядом и подменой: оборванная запись оставляла неполный .env, и повторный запуск
    # считал его готовым.
    cat > .new.env <<EOF
# Создан ops/install.sh $(date -u +%Y-%m-%dT%H:%M:%SZ). Пароли ниже — случайные.
NODEROOST_ADMIN_USER=admin
NODEROOST_ADMIN_PASSWORD=$ADMIN_PASSWORD
NODEROOST_JWT_SECRET=$(openssl rand -hex 32)
NODEROOST_EDGE_SECRET=$(openssl rand -hex 32)
NODEROOST_DB_PASSWORD=$(openssl rand -hex 16)
NODEROOST_JWT_TTL_MINUTES=720
NODEROOST_ADMIN_PASSWORD_RESET=0

# Домены. HS_DOMAIN ноды запоминают у себя: сменить его после подключения нод
# = переводить каждую ноду вручную.
NODEROOST_DOMAIN=$PANEL_DOMAIN
NODEROOST_HS_DOMAIN=$HS_DOMAIN
NODEROOST_DOMAIN_ALIASES=
NODEROOST_HS_DOMAIN_ALIASES=

# С каких адресов пускать в ПАНЕЛЬ. Control-сервер это не ограничивает —
# ноды подключаются откуда угодно.
NODEROOST_ALLOW_IPS=$ALLOW_IPS

NODEROOST_VERSION=$VERSION
NODEROOST_PANEL_IP=$PUBLIC_IP
NODEROOST_PANEL_URL=https://$PANEL_DOMAIN
NODEROOST_HEADSCALE_API_KEY=
COMPOSE_FILE=compose.yml:compose.tls.yml
EOF
    chmod 600 .new.env
    mv -f .new.env .env
    NEW_ENV=1
    ok ".env written"
fi

# Пропуск от caddy-docker-proxy попадает в регулярку nginx фронта: символы вроде
# . + * ( | ослабили бы проверку или не дали nginx стартовать. В уже
# существующем .env его могли вписать руками - проверяем до запуска.
EDGE_CHECK="$(sed -n 's/^NODEROOST_EDGE_SECRET=//p' .env | tail -1 | tr -d "\r\"' ")"
if [ -n "$EDGE_CHECK" ] && ! [[ "$EDGE_CHECK" =~ ^[A-Za-z0-9]{32,}$ ]]; then
    die "NODEROOST_EDGE_SECRET in $DIR/.env must be letters and digits only, at least 32 of them. Replace it with the output of: openssl rand -hex 32"
fi
unset EDGE_CHECK

if [ ! -f "$HS_CONF" ]; then
    say "Preparing the headscale config"
    sed "s|^server_url:.*|server_url: https://$HS_DOMAIN|" deploy/headscale/config.example.yaml > .git/noderoost-hs.new
    derp_set .git/noderoost-hs.new
    mv -fT .git/noderoost-hs.new "$HS_CONF"
    ok "server_url = https://$HS_DOMAIN, DERP on $PUBLIC_IP"
fi

# Бэкенд в контейнере работает не от root, а каталоги выше созданы здесь от
# root - без смены владельца панель не сможет писать бэкапы и конфиг headscale.
ops/data-owner.sh >/dev/null || die "could not set the owner of ./data"

# ── 4. Запуск ─────────────────────────────────────────────────────────────
# IPv6 в сети контейнеров (compose.ipv6.yml) - до первого up: без него клиент по
# IPv6 виден панели как адрес шлюза Docker. Помощник включает его, только если
# Docker создает такую сеть, а на повторном запуске сам пересоздает сеть.
say "Checking IPv6 for the container network"
bash ops/ipv6-net.sh --en || die "could not switch the container network (see above)"

say "Starting the containers"
# Локальные образы (db и при BUILD=1 панель) без provenance-аттестации: тогда
# update.sh, пересобирая их из кэша, получает тот же образ и не перезапускает Postgres.
export BUILDX_NO_DEFAULT_ATTESTATIONS=1
COMPOSE=(docker compose --env-file .env)
if [ "$BUILD" = 1 ]; then
    "${COMPOSE[@]}" build db backend frontend </dev/null
fi
# Бэкенд без ключа headscale не стартует — поднимаем остальное, ключ создаём ниже.
# Список сервисов берем из активных compose-файлов: сервиса caddy есть только у
# compose.tls.yml, и с compose.caddy.yml (свой caddy-docker-proxy, COMPOSE_FILE
# в .env) жесткий список обрывал установку на «no such service: caddy».
SERVICES="$("${COMPOSE[@]}" config --services </dev/null)" \
    || die "docker compose could not read the configuration (see above)"
FIRST=()
for s in $SERVICES; do
    [ "$s" = backend ] || FIRST+=("$s")
done
[ "${#FIRST[@]}" -gt 0 ] || die "docker compose config lists no services"
"${COMPOSE[@]}" up -d "${FIRST[@]}" </dev/null
# up не замечает правку примонтированного config.yaml
if [ -e "$HS_RESTART" ]; then
    "${COMPOSE[@]}" restart headscale </dev/null
    rm -f "$HS_RESTART"
fi

say "Waiting for headscale"
for i in $(seq 1 60); do
    if "${COMPOSE[@]}" exec -T headscale headscale users list >/dev/null 2>&1 </dev/null; then break; fi
    sleep 2
    [ "$i" = 60 ] && die "headscale did not come up, see: docker compose logs headscale"
done
ok "headscale is answering"

# Второй раз, и это не лишнее: базу нод headscale создает только что, при первом
# старте, с правами 0600 root - до этого момента ее просто не существовало, и
# первый вызов выше открыть ее панели не мог. Без этого шага на свежей
# установке молча не работают бэкапы и колонка с версией клиента в карточках.
ops/data-owner.sh >/dev/null || die "could not set the owner of ./data"

if ! grep -q '^NODEROOST_HEADSCALE_API_KEY=[^[:cntrl:]]' .env; then
    say "Creating a headscale API key for the panel"
    # || true: иначе упавший exec под pipefail завершал скрипт молча, без строки ниже.
    KEY="$("${COMPOSE[@]}" exec -T headscale headscale apikeys create --expiration 3650d 2>/dev/null </dev/null | tail -1 | tr -d '\r' || true)"
    [ -n "$KEY" ] || die "could not create the API key"
    # Ключ уходит в sed и .env: тот же допустимый набор символов, что в restore.sh.
    case "$KEY" in
        *[!a-zA-Z0-9._-]*) die "unexpected format of the new API key (see: docker compose logs headscale)" ;;
    esac
    sed -i "s|^NODEROOST_HEADSCALE_API_KEY=.*|NODEROOST_HEADSCALE_API_KEY=$KEY|" .env
    ok "key written to .env"
fi

"${COMPOSE[@]}" up -d </dev/null
say "Waiting for the panel"
for i in $(seq 1 60); do
    if "${COMPOSE[@]}" exec -T backend python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/api/health')" >/dev/null 2>&1 </dev/null; then break; fi
    sleep 2
    [ "$i" = 60 ] && die "the panel did not come up, see: docker compose logs backend"
done
ok "the panel is answering"

# ── 5. Хостовые помощники ─────────────────────────────────────────────────
# У бэкенда нет доступа к Docker (сознательно), поэтому перезапуск headscale
# после правки его config.yaml и снятие логов делает хост: systemd видит флаг
# от панели и запускает скрипт. Без этого «Настройки → DNS» и «Логи headscale»
# в панели не работают.
say "Installing the host helpers (DNS apply, headscale logs, watchdog)"
install -d /lib65/noderoost
sh ops/install-alert-helper.sh
# Во временный файл рядом и переименование: запись поверх (sed > файл) меняла
# байты под уже работающим root-скриптом (сторож из cron, hs-apply от systemd).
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
for f in hs-apply.sh hs-logs.sh; do
    put_helper "/lib65/noderoost/$f" sed "s|^APP_DIR=.*|APP_DIR=$DIR|" "ops/$f"
done
# Сторож панели: единственный, кто заметит смерть самой панели — она не может
# сообщить о ней своим же каналом. Путь к установке вписываем: скрипт лежит вне её.
put_helper /lib65/noderoost/panel-watchdog.sh \
    sed "s|^APP_ROOT=.*|APP_ROOT=\"\${NODEROOST_APP:-$DIR}\"|" ops/panel-watchdog.sh
echo '*/5 * * * * root /lib65/noderoost/panel-watchdog.sh' \
    > /etc/cron.d/noderoost-watchdog
chmod 644 /etc/cron.d/noderoost-watchdog
# Выгрузка бекапов наружу - только если реквизиты уже лежат рядом.
# Раньше скрипт надо было ставить и прописывать в cron руками по комментарию
# в его же шапке, и после переустановки выгрузка тихо пропадала.
if [ -r /lib65/noderoost/offsite.env ]; then
    put_helper /lib65/noderoost/backup-offsite.sh \
        sed "s|^APP_ROOT=.*|APP_ROOT=\"\${NODEROOST_APP:-$DIR}\"|" ops/backup-offsite.sh
    if [ ! -f /etc/cron.d/noderoost-offsite ]; then
        echo '30 3 * * * root /lib65/noderoost/backup-offsite.sh' \
            > /etc/cron.d/noderoost-offsite
        chmod 644 /etc/cron.d/noderoost-offsite
    fi
    ok "offsite backup enabled (nightly at 03:30)"
fi
for u in noderoost-hs-apply noderoost-hs-logs; do
    for ext in path service; do
        HELPER_MODE=644 put_helper "/etc/systemd/system/$u.$ext" \
            sed "s|/app/noderoost|$DIR|g" "ops/$u.$ext"
    done
done
systemctl daemon-reload
systemctl enable --now noderoost-hs-apply.path noderoost-hs-logs.path >/dev/null 2>&1 || true
ok "helpers in /lib65/noderoost, systemd is watching for flags, watchdog every 5 min"

# ── 6. Фаервол (по желанию) ───────────────────────────────────────────────
# Порты SSH. Раньше открывался только профиль OpenSSH (22/tcp): при sshd на
# другом порту ufw после enable отбрасывал новые SSH-подключения, и сервер
# оставался доступен только через консоль хостера. Берем порты из конфига sshd
# и те, на которых он реально слушает (их может быть несколько), плюс сокет
# systemd (ssh.socket в Ubuntu 22.10+: там слушает systemd, а не sshd).
ssh_ports() {
    local sshd
    sshd="$(command -v sshd 2>/dev/null || true)"
    [ -n "$sshd" ] || [ ! -x /usr/sbin/sshd ] || sshd=/usr/sbin/sshd
    {
        [ -z "$sshd" ] || "$sshd" -T 2>/dev/null </dev/null | awk '/^port /{print $2}' || true
        ss -Htlnp 2>/dev/null </dev/null | awk '/"sshd"/ {n = split($4, a, ":"); print a[n]}' || true
        # только активный сокет: неактивный юнит показывает 22 по умолчанию
        if systemctl is-active --quiet ssh.socket 2>/dev/null </dev/null; then
            systemctl show -p Listen ssh.socket 2>/dev/null </dev/null \
                | sed -n 's/^Listen=//p' | tr ' ' '\n' | sed -n 's/.*:\([0-9][0-9]*\)$/\1/p' || true
        fi
    } | awk '/^[0-9]+$/ && $1 >= 1 && $1 <= 65535 && !seen[$1]++'
}

if [ "$UFW" = 1 ]; then
    say "Configuring ufw"
    SSH_PORTS="$(ssh_ports || true)"
    if [ -z "$SSH_PORTS" ]; then
        # Включать фаервол, не зная порта SSH, значит рисковать доступом к серверу.
        warn "could not find the port sshd listens on - ufw left untouched"
        warn "open SSH and the panel by hand: ufw allow <ssh port>/tcp; ufw route allow 80/tcp;"
        warn "ufw route allow 443/tcp; ufw route allow 3478/udp; ufw default deny incoming; ufw enable"
    else
        command -v ufw >/dev/null 2>&1 || { apt-get update -qq </dev/null; apt-get install -y -qq ufw </dev/null; }
        # Существующие правила НЕ сбрасываем: на сервере может быть уже что-то нужное.
        # SSH разрешаем раньше запрета по умолчанию: на включенном ufw между ними
        # не должно быть момента, когда SSH закрыт.
        for p in $SSH_PORTS; do
            ufw allow "$p/tcp" >/dev/null
        done
        ufw default deny incoming >/dev/null
        ufw default allow outgoing >/dev/null
        # Порты, опубликованные Docker, идут через FORWARD — нужен именно route allow,
        # обычного allow мало.
        ufw route allow 80/tcp  >/dev/null
        ufw route allow 443/tcp >/dev/null
        ufw route allow 3478/udp >/dev/null
        ufw --force enable >/dev/null
        ok "allowed SSH ($(echo $SSH_PORTS | tr ' ' ',')/tcp), 80, 443 and 3478/udp (STUN for the embedded DERP)"
    fi
fi

# Имя, которое еще не ведет сюда, - самая частая причина, почему панель не открывается.
for d in "$PANEL_DOMAIN" "$HS_DOMAIN"; do
    FOUND="$(getent ahosts "$d" 2>/dev/null </dev/null | awk '!seen[$1]++ {print $1}' | tr '\n' ' ' || true)"
    case " $FOUND" in
        *" $PUBLIC_IP "*) ;;
        *) warn "$d points to ${FOUND:-nothing}, this server is $PUBLIC_IP: no certificate until DNS is right."
           case " $(echo $SERVICES) " in
               *" caddy "*) warn "Then run: cd $DIR && sudo docker compose restart caddy" ;;
           esac ;;
    esac
done

# Пароль в .env - только первый: на готовой панели он давно сменен, и показывать его
# значило выдавать неверный.
if [ "$NEW_ENV" = 1 ]; then
    ACCESS="  Login:           $(env_get NODEROOST_ADMIN_USER)
  Password:        $(env_get NODEROOST_ADMIN_PASSWORD)

  The password also sits in $DIR/.env — change it in the panel and turn on the
  second factor."
else
    ACCESS="
  Login and password are unchanged: the first password is in $DIR/.env,
  and if the current one is lost, see \"Locked out\" in docs/install.md."
fi
cat <<EOF

  NodeRoost is installed.

  Panel:           https://$PANEL_DOMAIN
  Control server:  https://$HS_DOMAIN
$ACCESS
  Let's Encrypt issues the certificates on the first request: if
  the page does not open straight away, wait half a minute and reload.

  Next: "Add server" in the panel hands you the command to join a node.

EOF
}
