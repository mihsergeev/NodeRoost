"""Генерация самодостаточных скриптов подключения ноды к тайлнету.

Скрипт ставит ОФИЦИАЛЬНЫЙ клиент Tailscale пиновой версии и выполняет
`tailscale up --login-server=<hs> --authkey=<one-time>`. Нода ходит только в
control-сервер headscale, в панель — нет.

Скрипт часто вставляют прямо в терминал, поэтому ПЕРВОЙ строкой каждый шаблон
гасит запись истории шелла — иначе одноразовый ключ осел бы в ~/.bash_history
(или в ConsoleHost_history.txt у PowerShell). Именно первой: bash пишет в историю
каждую строку по мере выполнения, так что всё, что стоит выше, туда попадёт.
HISTFILE НЕ трогаем — это ломало бы сохранение истории всей сессии пользователя.

Плейсхолдеры подставляются через .replace() (а не format/f-string), чтобы не
конфликтовать с шелловскими ${...} и PowerShell-$.
"""

import re

from app.agent import CLEANUP, CLEANUP_CA
from app.config import Settings

# --- Linux (POSIX sh, статический тарбол нужной версии + systemd) ---
_LINUX_TEMPLATE = r"""#!/usr/bin/env sh
if [ -n "$BASH_VERSION" ]; then set +o history; fi
# ^ ПЕРВОЙ строкой, до всего остального: при вставке в терминал bash пишет в
# историю каждую строку по мере выполнения, поэтому всё, что стоит выше, туда
# попадёт. Так одноразовый ключ ниже в историю не уходит.
# Проверка на bash обязательна: `set` — специальный встроенный оператор, и в dash
# (/bin/sh в Debian/Ubuntu) неизвестная опция +o history роняет весь скрипт молча —
# `|| true` не спасает. Без проверки `sh join.sh` умирал бы на первой же строке.
# NodeRoost — подключение этой машины к тайлнету. Запускать под root:
#   curl ... | sudo sh   ИЛИ   sudo sh nodroost-join.sh
# Все дальше - один блок: sh разбирает его целиком и только потом выполняет.
# Скрипт, который оборвался при скачивании, не выполнится наполовину.
{
set -e
VER="@@VER@@"
LOGIN="@@LOGIN@@"
KEY="@@KEY@@"
NAME="@@NAME@@"
# Свой каталог вместо фиксированных имён в общем /tmp: скрипт идёт под root, а
# на машине, которую подключают, могут быть и другие пользователи. Симлинк,
# подложенный заранее под предсказуемое имя, увёл бы запись root по чужому пути.
NRTMP=$(mktemp -d)
trap 'rm -rf "$NRTMP"' EXIT
trap 'exit 130' INT TERM HUP
# Ключ - файлом: в аргументах команды его видел бы через ps любой пользователь
# этой машины.
(umask 077; printf '%s' "$KEY" > "$NRTMP/key")

ARCH=$(uname -m)
case "$ARCH" in
  x86_64|amd64) A=amd64 ;;
  aarch64|arm64) A=arm64 ;;
  armv[5-8]*) A=arm ;;
  i?86) A=386 ;;
  riscv64) A=riscv64 ;;
  *) A="" ;;
esac

# Без /dev/net/tun служба Tailscale не запускается, и совет «запустите ее» был
# тупиком: так устроены контейнеры LXC (Proxmox), пока им не разрешили tun.
[ -c /dev/net/tun ] || modprobe tun 2>/dev/null || true
no_tun() {
  [ ! -c /dev/net/tun ] || return 1
  echo "NodeRoost: на машине нет /dev/net/tun, без него Tailscale не работает." >&2
  echo "  Если это контейнер LXC, разрешите ему tun на хосте. Proxmox: контейнер -> Resources -> Add ->" >&2
  echo "  Device Passthrough -> /dev/net/tun, затем перезапустите контейнер и повторите команду." >&2
}

# У клиента из snap свой /tmp и своя служба: ключ он не прочитает, агент его не увидит.
case "$(readlink -f "$(command -v tailscale 2>/dev/null)" 2>/dev/null) $(command -v tailscale 2>/dev/null)" in
  */snap/*|*/bin/snap\ *)
    echo "NodeRoost: Tailscale стоит из snap, с ним панель не работает. Удалите его (snap remove tailscale)" >&2
    echo "  и повторите команду: скрипт поставит обычный клиент." >&2
    exit 1 ;;
esac

if ! command -v tailscale >/dev/null 2>&1; then
  if no_tun; then exit 1; fi
  if ! command -v systemctl >/dev/null 2>&1 && command -v apk >/dev/null 2>&1; then
    echo "NodeRoost: на Alpine клиент ставится из пакета: apk add tailscale. Поставьте и повторите команду." >&2
    exit 1
  fi
  if [ -z "$A" ]; then
    echo "NodeRoost: для процессора $ARCH готового клиента нет — поставьте Tailscale сами и повторите." >&2
    exit 1
  fi
  command -v tar >/dev/null 2>&1 || {
    echo "NodeRoost: на машине нет tar - поставьте его и повторите." >&2
    exit 1
  }
  echo "NodeRoost: ставлю Tailscale $VER ($A)…"
  TMP="$NRTMP/pkg"
  mkdir "$TMP"
  # сначала наш мирор, при неудаче — официальный pkgs.tailscale.com
  PKG="tailscale_${VER}_${A}.tgz"
  SRC="@@PKGBASE@@"
  # Зеркало, которое отдало часть файла и замерло, - тоже неудача.
  fetch() { curl -fsSL "$@" --connect-timeout 15 --speed-limit 1000 --speed-time 30; }
  if ! fetch "$SRC/$PKG" -o "$TMP/ts.tgz" 2>/dev/null; then
    SRC="https://pkgs.tailscale.com/stable"
    fetch "$SRC/$PKG" -o "$TMP/ts.tgz"
  fi
  # Сумма с того же источника обнаруживает повреждение архива. Устанавливать
  # tailscaled под root можно только после успешной сверки полного SHA-256.
  checksum_error() {
    echo "NodeRoost: $1 - установка остановлена." >&2
    echo "  источник: $SRC. Обновите зеркало в панели (Настройки -> клиент Tailscale)." >&2
    exit 1
  }
  fetch "$SRC/$PKG.sha256" -o "$TMP/ts.sha256" 2>/dev/null \
    || checksum_error "контрольной суммы для $PKG нет"
  WANT=$(awk 'NR == 1 {print $1; exit}' "$TMP/ts.sha256" | tr -d '\r')
  case "$WANT" in
    ''|*[!0123456789abcdefABCDEF]*) checksum_error "неверный SHA-256 для $PKG" ;;
  esac
  [ "${#WANT}" -eq 64 ] || checksum_error "неверный SHA-256 для $PKG"
  WANT=$(printf '%s' "$WANT" | tr 'ABCDEF' 'abcdef')
  GOT=$(sha256sum "$TMP/ts.tgz" 2>/dev/null) \
    || checksum_error "не удалось вычислить SHA-256 для $PKG"
  [ "$WANT" = "${GOT%% *}" ] || checksum_error "контрольная сумма Tailscale не сошлась"
  tar -xzf "$TMP/ts.tgz" -C "$TMP"
  D="$TMP/tailscale_${VER}_${A}"
  # tailscale - последним и одним переименованием: по нему выше решаем, что клиент
  # уже стоит. Прерванная установка (кончилось место, оборвался SSH) оставляла его
  # без tailscaled, и повтор той же команды ничего не чинил.
  install -m755 "$D/tailscaled" /usr/sbin/tailscaled
  if command -v systemctl >/dev/null 2>&1; then
    install -m644 "$D/systemd/tailscaled.service" /etc/systemd/system/tailscaled.service
    [ -f "$D/systemd/tailscaled.defaults" ] && install -m644 "$D/systemd/tailscaled.defaults" /etc/default/tailscaled || true
    mkdir -p /var/lib/tailscale /run/tailscale
    systemctl daemon-reload
    systemctl enable --now tailscaled
    sleep 2
  else
    echo "NodeRoost: systemd не найден — запустите tailscaled вручную." >&2
  fi
  install -m755 "$D/tailscale" /usr/bin/.tailscale.noderoost
  mv -f /usr/bin/.tailscale.noderoost /usr/bin/tailscale
fi
# Клиент мог уже стоять с остановленной или выключенной службой: без нее up падал
# с «failed to connect to local tailscaled», и повтор команды не помогал. Включаем
# и автозапуск, иначе нода пропала бы из сети после перезагрузки.
if command -v systemctl >/dev/null 2>&1 && systemctl cat tailscaled.service >/dev/null 2>&1; then
  systemctl enable tailscaled >/dev/null 2>&1 || true
  if ! systemctl is-active --quiet tailscaled; then
    echo "NodeRoost: служба tailscaled остановлена - запускаю."
    systemctl start tailscaled || {
      no_tun || echo "NodeRoost: служба tailscaled не запустилась. Причина: journalctl -u tailscaled -n 30" >&2
      exit 1
    }
    sleep 2
  fi
elif command -v rc-service >/dev/null 2>&1 && rc-service -e tailscale 2>/dev/null; then
  # Alpine: то же самое через OpenRC
  rc-update add tailscale default >/dev/null 2>&1 || true
  if ! rc-service -q tailscale status >/dev/null 2>&1; then
    echo "NodeRoost: служба tailscale остановлена - запускаю."
    rc-service tailscale start || {
      no_tun || echo "NodeRoost: служба tailscale не запустилась. Причина: rc-service tailscale start" >&2
      exit 1
    }
    sleep 2
  fi
fi
@@CAROOT@@
# --reset обязателен: если на машине уже стояли какие-то настройки Tailscale
# (например --exit-node-allow-lan-access от прошлого выхода через шлюз),
# `tailscale up` отказывается их менять — «requires mentioning all non-default
# flags» — и подключение падает. Мы задаём состояние ноды целиком, поэтому
# сбрасываем прежнее.
# Машина могла быть привязана к ДРУГОМУ control-серверу (переезд с другой панели
# или из чужого тайлнета). Tailscale в этом случае отказывается менять сервер и
# просит --force-reauth — раньше скрипт просто падал с его английской строкой.
# Пробуем как обычно, а на этом отказе переспрашиваем с force-reauth, сказав почему.
# --reset снимает и то, что поставил агент панели: маршруты и выход через шлюз.
# Стираем его отметку «применено», чтобы он поставил их снова: сам он сравнивает
# только задание, а оно не изменилось. До - на случай обрыва, после - на случай
# прогона агента, который шел в это же время.
AGENT_STATE=/lib65/noderoost-agent/state
AGENT_SH=/lib65/noderoost-agent/apply.sh
# Агента на время подключения останавливаем: прогон, попавший на эти секунды,
# объявил бы маршруты прежней панели уже в новой сети. Не вышло подключиться -
# возвращаем как было.
AGENT_ON=""
if [ -f "$AGENT_SH" ] && systemctl is-active --quiet noderoost-agent.timer 2>/dev/null; then
    AGENT_ON=1
    trap 'rm -rf "$NRTMP"; [ -z "$AGENT_ON" ] || systemctl start noderoost-agent.timer' EXIT
fi
if [ -f "$AGENT_SH" ]; then
    systemctl stop noderoost-agent.timer >/dev/null 2>&1 || true
    systemctl kill -s KILL noderoost-agent.service >/dev/null 2>&1 || true
    systemctl stop noderoost-agent.service >/dev/null 2>&1 || true
fi
rm -f "$AGENT_STATE"
@@UP@@rm -f "$NRTMP/nr-up.err" "$AGENT_STATE"
AGENT_ON=""
# Своего агента узнаем и по прежним именам control-сервера: он поставлен до их
# смены и продолжает работать.
AGENT_OWN=""
if [ -f "$AGENT_SH" ]; then
    for H in @@OWNHOSTS@@; do
        if grep -qF "://$H/agent/" "$AGENT_SH"; then AGENT_OWN=1; fi
    done
fi
if [ -n "$AGENT_OWN" ]; then
    # Свой агент. Включаем, даже если таймер выключен: его гасил переезд на другую
    # панель, и после возвращения нода молча оставалась без маршрутов.
    systemctl enable --now noderoost-agent.timer >/dev/null 2>&1 \
        || echo "NodeRoost: агент панели не запустился - поставьте его заново из карточки ноды." >&2
elif [ -f "$AGENT_SH" ]; then
    # Агент прежней панели в новой сети не нужен: он вернул бы сюда маршруты и
    # выход, которые ему задает она. Убираем и то, что он настроил на машине.
    systemctl disable --now noderoost-agent.timer >/dev/null 2>&1 || true
    (
set +e
@@AGENTCLEAN@@
rm -f /lib65/noderoost-agent/panel-route /lib65/noderoost-agent/panel-addrs \
  /lib65/noderoost-agent/forward.prev /lib65/noderoost-agent/rp-filter \
  /lib65/noderoost-agent/ca-pending /lib65/noderoost-agent/ca-checked \
  /lib65/noderoost-agent/reported \
  /lib65/noderoost-agent/reported-release
    )
    echo "NodeRoost: на машине был агент другой панели - остановлен. Нужны маршруты или сертификаты - поставьте агента из карточки ноды." >&2
fi
# Докладываем то, ЧТО ЕСТЬ, а не то, что просили. На машине, уже подключённой к
# этой сети, `tailscale up` возвращает 0 при любом ключе — ключ ей не нужен, и
# скрипт с просроченным ключом бодро писал «нода подключена», хотя в панели не
# появлялось ничего.
#
# Спрашиваем DNSName, а не HostName: первое выдаёт control-сервер (это и есть имя
# записи в панели), второе — то, как машина назвала себя сама, и оно совпадёт с
# запрошенным всегда, даже когда никакой новой ноды не завелось.
# Читаем не сразу: сведения о себе на ноде обновляются через секунду-другую
# после регистрации, и первый же ответ показывал прежние имя и адрес.
REAL=""; ADDR=""
i=0
while [ $i -lt 10 ]; do
    STATUS="$(tailscale status --json --peers=false 2>/dev/null || true)"
    FQDN="$(printf '%s\n' "$STATUS" | sed -n 's/.*"DNSName" *: *"\([^".][^"]*\.[^"]*\)".*/\1/p' | head -1)"
    REAL="${FQDN%%.*}"
    ADDR="$(tailscale ip -4 2>/dev/null | head -1)"
    [ "$REAL" = "$NAME" ] && break
    i=$((i + 1))
    sleep 1
done
if [ -z "$REAL" ]; then
    echo "NodeRoost: подключение не подтвердилось — проверьте 'tailscale status'." >&2
    exit 1
fi
if [ "$REAL" != "$NAME" ]; then
    # headscale дает занятому имени номер: это не прежняя запись этой машины
    case "$REAL" in
      "$NAME"-[0-9]*)
        echo "NodeRoost: имя \"$NAME\" в сети уже занято, эта машина записана как \"$REAL\" ($ADDR)."
        echo "Переименовать её можно в панели.";;
      *)
        echo "NodeRoost: машина уже была в этой сети как \"$REAL\" ($ADDR) — использована её запись."
        echo "Панель переименует её в \"$NAME\" в течение минуты, если это имя свободно.";;
    esac
else
    echo "NodeRoost: нода \"$REAL\" подключена ($ADDR)."
fi
# DNSName есть и при выключенном MagicDNS. Проверяем настройку сети и
# локальный accept-dns, затем NSS, через который имя разрешают приложения.
if [ -n "$ADDR" ] &&
   printf '%s\n' "$STATUS" | grep -Eq '^[[:space:]]*"MagicDNSEnabled" *: *true[,[:space:]]*$' &&
   command -v getent >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1 &&
   timeout 5 tailscale debug prefs 2>/dev/null | grep -Eq '^[[:space:]]*"CorpDNS" *: *true[,[:space:]]*$' &&
   ! timeout 5 getent hosts "$FQDN" >/dev/null 2>&1; then
    echo "NodeRoost: системный DNS не разрешает $FQDN." >&2
    echo "Проверьте локальный фаервол (sudo ufw status numbered): исходящий UDP/TCP 53 к 100.100.100.100 через tailscale0." >&2
fi
# возвращаем запись истории (если скрипт упал раньше — просто откройте новый шелл)
if [ -n "$BASH_VERSION" ]; then set -o history; fi
}
"""

# --- Windows (PowerShell от администратора, MSI нужной версии) ---
# Весь скрипт — ОДИН блок `& { ... }` намеренно. Его вставляют в консоль целиком,
# а PowerShell выполняет вставленное построчно: без блока падение установщика не
# останавливало остальное, и человек получал каскад вторичных ошибок («имя
# tailscale.exe не распознано», «подключение не подтвердилось»), из которых
# настоящая причина не видна вовсе. Блок выполняется как одно целое, и первый же
# throw обрывает всё.
_WINDOWS_TEMPLATE = r"""# NodeRoost — подключение этой машины к тайлнету.
# Запускать в PowerShell ОТ АДМИНИСТРАТОРА.
& {
$ErrorActionPreference = 'Stop'
# Одноразовый ключ не должен попасть в историю PSReadLine (ConsoleHost_history.txt)
try { Set-PSReadLineOption -HistorySaveStyle SaveNothing } catch {}
# Не throw: PowerShell обкладывает его текст своими строками и печатает дважды.
function Write-Bad { foreach ($line in $args) { Write-Host $line -ForegroundColor Red } }
$ver   = '@@VER@@'
$login = '@@LOGIN@@'
$key   = '@@KEY@@'
$name  = '@@NAME@@'

# Права проверяем ПЕРВЫМ делом: без них msiexec /quiet молча не ставит ничего, и
# дальше всё разваливается по причине, которую уже не видно.
$admin = ([Security.Principal.WindowsPrincipal] `
  [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
  Write-Host "NodeRoost: нужен PowerShell ОТ АДМИНИСТРАТОРА." -ForegroundColor Red
  Write-Host "  Пуск → «Windows PowerShell» → правой кнопкой → «Запуск от имени администратора»,"
  Write-Host "  затем вставьте команду заново."
  return
}

# У 32-разрядного PowerShell своя «архитектура», настоящая - во второй переменной.
$cpu = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
$arch = switch ($cpu) {
  'AMD64' { 'amd64' }
  'ARM64' { 'arm64' }
  'x86'   { 'x86' }
  default { 'amd64' }
}
# Путь к клиенту ищем, а не угадываем: на 32-разрядном PowerShell $env:ProgramFiles
# указывает в Program Files (x86), а Tailscale ставится в 64-разрядный каталог.
function Find-Tailscale {
  @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:ProgramW6432, 'C:\Program Files') |
    Where-Object { $_ } | ForEach-Object { Join-Path $_ 'Tailscale\tailscale.exe' } |
    Where-Object { Test-Path $_ } | Select-Object -First 1
}
# Клиент не старше нашего оставляем: ниже имеющейся установщик не ставит, а та же
# версия поставилась бы заново и оборвала бы вход на машину через эту сеть.
$ts = Find-Tailscale
$have = $null
if ($ts) { try { $have = [version]((@(& $ts version)[0] -split '-')[0].Trim()) } catch {} }
if ($have -and $have -ge [version]$ver) {
  Write-Host "NodeRoost: Tailscale $have уже установлен."
} else {
# С полосой загрузки PowerShell 5.1 качает установщик минутами.
$ProgressPreference = 'SilentlyContinue'
$work = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ('noderoost-' + [Guid]::NewGuid().ToString('N')))
$msi = Join-Path $work.FullName "tailscale-setup-$ver-$arch.msi"
$log = Join-Path $env:TEMP 'noderoost-tailscale-install.log'
try {
  Write-Host "NodeRoost: скачиваю Tailscale $ver ($arch)…"
  # Сначала наше зеркало, при ошибке загрузки - официальный pkgs.tailscale.com.
  try { Invoke-WebRequest "@@PKGBASE@@/tailscale-setup-$ver-$arch.msi" -OutFile $msi }
  catch {
    try { Invoke-WebRequest "https://pkgs.tailscale.com/stable/tailscale-setup-$ver-$arch.msi" -OutFile $msi }
    catch {
      Write-Bad "NodeRoost: Tailscale не скачался ни с $login, ни с pkgs.tailscale.com. Проверьте доступ в интернет." $_.Exception.Message
      return
    }
  }
  # Формат MSI ничего не говорит об издателе. Проверяем Authenticode и
  # регистрацию Tailscale Inc. в Канаде, не закрепляя сменяемый сертификат.
  $signature = Get-AuthenticodeSignature -LiteralPath $msi
  $subject = $signature.SignerCertificate.Subject
  if ($signature.Status -ne 'Valid' -or
      $signature.SignerCertificate.GetNameInfo([System.Security.Cryptography.X509Certificates.X509NameType]::SimpleName, $false) -cne 'Tailscale Inc.' -or
      $subject -cnotmatch '(?:^|,\s*)CN=Tailscale Inc\.(?:,|$)' -or
      $subject -cnotmatch '(?:^|,\s*)O=Tailscale Inc\.(?:,|$)' -or
      $subject -cnotmatch '(?:^|,\s*)C=CA(?:,|$)' -or
      $subject -cnotmatch '(?:^|,\s*)SERIALNUMBER=1131559-5(?:,|$)') {
    Write-Bad "NodeRoost: не удалось подтвердить подпись установщика Tailscale ($($signature.Status)). Установка остановлена."
    return
  }
  # Проверяем код возврата и сохраняем подробный лог для диагностики.
  $p = Start-Process msiexec.exe -Wait -PassThru -ArgumentList `
    '/i', "`"$msi`"", '/quiet', '/norestart', '/l*v', "`"$log`""
} finally {
  Remove-Item -LiteralPath $work.FullName -Recurse -Force -ErrorAction SilentlyContinue
}
if ($p.ExitCode -eq 3010) {
  Write-Host "NodeRoost: установщик просит перезагрузку — продолжаю, но перезагрузите машину позже."
} elseif ($p.ExitCode -ne 0) {
  $why = switch ($p.ExitCode) {
    1603 { 'внутренняя ошибка установки (часто — антивирус или остатки прошлой версии)' }
    1618 { 'параллельно идёт другая установка Windows — дождитесь её и повторите' }
    1625 { 'установка запрещена политикой системы' }
    1619 { 'установщик не читается (битая загрузка)' }
    default { 'см. лог' }
  }
  Write-Bad "NodeRoost: установка Tailscale не удалась (msiexec $($p.ExitCode): $why). Подробности: $log"
  return
}

$ts = Find-Tailscale
if (-not $ts) {
  Write-Bad "NodeRoost: Tailscale установился, но tailscale.exe не найден. Загляните в $log."
  return
}
}
@@CAROOT@@
# Клиент новее нашего мог стоять с остановленной службой (см. linux-шаблон).
$svc = Get-Service -Name Tailscale -ErrorAction SilentlyContinue
if ($svc -and $svc.Status -ne 'Running') {
  Write-Host "NodeRoost: служба Tailscale остановлена - запускаю."
  Set-Service -Name Tailscale -StartupType Automatic
  Start-Service -Name Tailscale
}
# --reset: см. пояснение в linux-шаблоне — без него `tailscale up` не меняет
# настройки на машине, где уже был задан любой неявный флаг.
# Машина могла быть привязана к ДРУГОМУ control-серверу (см. пояснение в
# linux-шаблоне): Tailscale просит --force-reauth, и без него подключение падало.
# Со Stop PowerShell 5.1 считает ошибкой любую строку в stderr и обрывал скрипт
# раньше проверки кода возврата, даже на предупреждении удачного подключения.
$ErrorActionPreference = 'Continue'
# Машину удалили из панели, а клиент на ней работал: обычный up тогда не завершался.
$reauth = @(@@REAUTH@@)
$before = "$(& $ts status --json --peers=false 2>$null)"
if (($before -match '"BackendState":\s*"NeedsLogin"' -and $before -match '"HaveNodeKey":\s*true') -or
    $before -match '"BackendState":\s*"Stopped"') { $reauth = @('--force-reauth') }
# Без --unattended Windows выходит из сети, как только никто не вошел в систему:
# сервер пропадал после каждой перезагрузки. Устройству не включаем, но и
# включенное человеком --reset снимать не должен.
$stay = @(@@STAY@@)
if ("$(& $ts debug prefs 2>$null)" -match '"ForceDaemon":\s*true') { $stay = @('--unattended') }
$err = & $ts up --reset --login-server=$login --timeout=120s @reauth @stay --authkey=$key --hostname=$name @@EXTRA@@ 2>&1
if ($LASTEXITCODE -ne 0 -and "$err" -match "without --force-reauth") {
  Write-Host "NodeRoost: машина была подключена к другому control-серверу — переключаю."
  $err = & $ts up --reset --force-reauth --login-server=$login --timeout=120s @stay --authkey=$key --hostname=$name @@EXTRA@@ 2>&1
}
$ok = $LASTEXITCODE -eq 0
# «Готово» от up еще не связь (см. пояснение в шаблоне для Linux).
function Wait-Online {
  for ($i = 0; $i -lt 15; $i++) {
    if ("$(& $ts status --json --peers=false 2>$null)" -match '"Online":\s*true') { return $true }
    Start-Sleep -Seconds 1
  }
  return $false
}
# Клиент порой отправляет ключ дважды, и второй запрос получает отказ, хотя первый
# уже записал машину в сеть (см. пояснение в шаблоне для Linux).
if (-not $ok -and "$err" -match 'authkey.*used') {
  for ($n = 0; $n -lt 2 -and -not $ok; $n++) {
    & $ts down --accept-risk=lose-ssh 2>&1 | Out-Null
    & $ts up --reset --login-server=$login --timeout=8s @stay --hostname=$name @@EXTRA@@ 2>&1 | Out-Null
    if ($LASTEXITCODE -eq 0) { $ok = Wait-Online }
  }
} elseif ($ok -and -not (Wait-Online)) {
  $ok = $false
  $err = @(& $ts status --json --peers=false 2>$null) -match 'login error.*auth ?key'
  if (-not $err) { $err = "NodeRoost: клиент включен, но связи с $login нет. Проверьте, что он открывается с этой машины в браузере." }
}
if (-not $ok) {
  Write-Bad ("$err".Trim())
  if ("$err" -match 'authkey.*used') {
    Write-Bad "NodeRoost: по этой команде уже подключили машину. Для каждой машины возьмите в панели свою команду."
  } elseif ("$err" -match 'authkey.*expired') {
    Write-Bad "NodeRoost: срок команды вышел. Возьмите в панели новую."
  } elseif ("$err" -match 'timeout') {
    Write-Bad "NodeRoost: $login не ответил за 2 минуты. Проверьте, что он открывается с этой машины в браузере."
  } else {
    Write-Bad "NodeRoost: машина не подключена."
  }
  return
}
$ErrorActionPreference = 'Stop'
# Докладываем то, ЧТО ЕСТЬ (см. пояснение в linux-шаблоне): на машине, уже
# подключённой к этой сети, `tailscale up` не ругается ни на какой ключ, включая
# просроченный, и отчёт «нода подключена» оказывался неправдой.
# Читаем не сразу: сведения о себе обновляются через секунду-другую после
# регистрации, и первый же ответ показывал прежние имя и адрес.
$real = $null; $addr = $null
for ($i = 0; $i -lt 10; $i++) {
  try {
    $st = & $ts status --json | ConvertFrom-Json
    $real = ($st.Self.DNSName -split '\.')[0]
    $addr = @($st.Self.TailscaleIPs)[0]
  } catch {}
  if ($real -eq $name) { break }
  Start-Sleep -Seconds 1
}
if (-not $real) {
  Write-Bad "NodeRoost: подключение не подтвердилось — проверьте '$ts status'."
} elseif ($real -match ('^' + [regex]::Escape($name) + '-\d+$')) {
  Write-Host "NodeRoost: имя `"$name`" в сети уже занято, эта машина записана как `"$real`" ($addr)."
  Write-Host "Переименовать её можно в панели."
} elseif ($real -ne $name) {
  Write-Host "NodeRoost: машина уже была в этой сети как `"$real`" ($addr) — использована её запись."
  Write-Host "Панель переименует её в `"$name`" в течение минуты, если это имя свободно."
} else {
  Write-Host "NodeRoost: нода `"$real`" подключена ($addr)."
}
}
"""

# --- вызов tailscale up, общий для Linux и macOS ---
_UP_SH = r"""# Машину удалили из панели, а клиент на ней работал: обычный up тогда не завершался,
# хотя нода уже была в сети. После tailscale down up отвечал «готово» по прежней
# сети, не проверив ключ, и скрипт докладывал о подключении, которого не было.
REAUTH="@@REAUTH@@"
case "$(tailscale status --json --peers=false 2>/dev/null || true)" in
  *'"BackendState": "NeedsLogin"'*'"HaveNodeKey": true'*|*'"BackendState": "Stopped"'*) REAUTH=--force-reauth ;;
esac
# Старому клиенту control-сервер не отвечает отказом, и без срока up ждал бы вечно.
TSV="$(tailscale version 2>/dev/null | head -1 || true)"
WAIT=120s; OLD=""
case "$TSV" in 1.[0-9].*|1.[1-7][0-9].*) OLD=1; WAIT=45s ;; esac
nr_up() {
    tailscale up --reset --login-server="$LOGIN" --timeout="$WAIT" "$@" --authkey="file:$NRTMP/key" --hostname="$NAME" @@EXTRA@@ 2>"$NRTMP/nr-up.err"
}
# «Готово» от up еще не связь: если запись машины удалена, а ключ уже использован,
# или сервер молчит, клиент отвечает так же. Спрашиваем, на связи ли он.
nr_online() {
    for I in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
        if tailscale status --json --peers=false 2>/dev/null | grep -q '"Online": true'; then return 0; fi
        sleep 1
    done
    return 1
}
echo "NodeRoost: подключаюсь к $LOGIN"
UP=1
nr_up $REAUTH || UP=""
if [ -z "$UP" ] && grep -q "without --force-reauth" "$NRTMP/nr-up.err"; then
    echo "NodeRoost: машина была подключена к другому control-серверу — переключаю."
    UP=1
    nr_up --force-reauth || UP=""
fi
# Клиент порой отправляет ключ дважды: первый запрос записывает машину в сеть, а
# второй получает «ключ уже использован», и она остается без связи. Поэтому
# спрашиваем сервер еще раз, уже без ключа: своей записи он ответит. Через down,
# иначе up считает, что менять нечего, и к серверу не обращается. Если запись до
# этого удаляли, после первого захода клиент на связи, но висит в Starting: второй
# заход это снимает.
if [ -z "$UP" ] && grep -qi "authkey.*used" "$NRTMP/nr-up.err"; then
    for N in 1 2; do
        tailscale down --accept-risk=lose-ssh >/dev/null 2>&1 || true
        if tailscale up --reset --login-server="$LOGIN" --timeout=8s --hostname="$NAME" @@EXTRA@@ >/dev/null 2>&1 && nr_online; then UP=1; break; fi
    done
elif [ -n "$UP" ] && ! nr_online; then
    UP=""
    tailscale status --json --peers=false 2>/dev/null | grep -iE "login error.*auth ?key" > "$NRTMP/nr-up.err" ||
        echo "NodeRoost: клиент включен, но связи с $LOGIN нет. Проверьте, что с машины он открывается: curl -I $LOGIN" > "$NRTMP/nr-up.err"
fi
if [ -z "$UP" ]; then
    cat "$NRTMP/nr-up.err" >&2
    if grep -q "failed to connect to local" "$NRTMP/nr-up.err"; then
        no_tun || echo "NodeRoost: служба tailscaled на машине не запущена. Запустите ее и повторите команду." >&2
    elif grep -q "accept-risk=lose-ssh" "$NRTMP/nr-up.err"; then
        echo "NodeRoost: вы зашли на машину через ту сеть Tailscale, которую меняете, и связь оборвалась бы." >&2
        echo "  Зайдите по внешнему адресу или через консоль и повторите команду. Ничего не изменено." >&2
    elif grep -qi "authkey.*used" "$NRTMP/nr-up.err"; then
        echo "NodeRoost: по этой команде уже подключили машину. Для каждой машины возьмите в панели свою команду." >&2
    elif grep -qi "authkey.*expired" "$NRTMP/nr-up.err"; then
        echo "NodeRoost: срок команды вышел. Возьмите в панели новую." >&2
    elif grep -qi "invalid pre auth key" "$NRTMP/nr-up.err"; then
        echo "NodeRoost: ключ из этой команды в сети больше не действует. Возьмите в панели новую." >&2
    elif grep -q "tailscaled server version" "$NRTMP/nr-up.err"; then
        echo "NodeRoost: Tailscale на машине обновили, а его служба работает прежней версии." >&2
        echo "  Перезапустите ее (@@RESTART@@) и повторите команду." >&2
    elif [ -n "$OLD" ]; then
        echo "NodeRoost: Tailscale $TSV скорее всего слишком старый для этой сети. Обновите его:" >&2
        echo "  tailscale update (или пакет tailscale через apt, dnf, apk, brew) - и повторите команду." >&2
    elif grep -qi "timeout" "$NRTMP/nr-up.err"; then
        echo "NodeRoost: $LOGIN не ответил за $WAIT. Проверьте, что с машины он открывается: curl -I $LOGIN" >&2
    fi
    exit 1
fi
"""

# --- macOS (Терминал, CLI-клиент через Homebrew) ---
# У Mac-версии в App Store нельзя задать свой control-сервер, поэтому ставим
# CLI-вариант через brew (он умеет --login-server). Версия — из brew (не пиновая:
# у brew нет простого пиннинга), @@VER@@/@@PKGBASE@@ здесь не используются.
_MACOS_TEMPLATE = r"""#!/bin/sh
if [ -n "$BASH_VERSION" ]; then set +o history; fi
# ^ первой строкой, чтобы ключ ниже не попал в историю. В zsh (по умолчанию в
# macOS) такой опции нет — там строка ничего не делает, и ключ в историю попадёт.
# Не хотите этого — сохраните скрипт в файл и запустите: sh join.sh
# Проверка на bash обязательна: в dash `set +o history` — ошибка специального
# встроенного оператора, а она роняет весь скрипт молча, невзирая на `|| true`.
# NodeRoost — подключение этого Mac к тайлнету. Запускать в Терминале.
# Нужен Homebrew (https://brew.sh). Ставит CLI-клиент Tailscale (без меню-бара).
# Все дальше - один блок: sh разбирает его целиком и только потом выполняет.
# Скрипт, который оборвался при скачивании, не выполнится наполовину.
{
set -e
LOGIN="@@LOGIN@@"
KEY="@@KEY@@"
NAME="@@NAME@@"
# Свой каталог вместо фиксированных имён в общем /tmp: часть команд ниже идёт
# под sudo, а предсказуемое имя в общем каталоге можно подменить симлинком.
NRTMP=$(mktemp -d)
trap 'rm -rf "$NRTMP"' EXIT
trap 'exit 130' INT TERM HUP
# Ключ - файлом: в аргументах команды его видел бы через ps любой пользователь
# этой машины.
(umask 077; printf '%s' "$KEY" > "$NRTMP/key")

# Homebrew кладет программы в /opt/homebrew (Intel - /usr/local), а в PATH этот
# каталог есть не в каждом сеансе: скрипт просил поставить уже стоящий Homebrew.
for D in /opt/homebrew/bin /usr/local/bin; do
  case ":$PATH:" in
    *":$D:"*) ;;
    *) if [ -d "$D" ]; then PATH="$PATH:$D"; fi ;;
  esac
done

if ! command -v tailscale >/dev/null 2>&1; then
  # Два клиента на одном Mac спорят за адреса и DNS сети.
  if [ -d /Applications/Tailscale.app ]; then
    echo "NodeRoost: на Mac стоит приложение Tailscale, второй клиент рядом с ним работать не будет." >&2
    echo "  Закройте приложение, удалите его из папки «Программы» и повторите команду." >&2
    exit 1
  fi
  if ! command -v brew >/dev/null 2>&1; then
    echo "NodeRoost: нужен Homebrew — поставьте с https://brew.sh и повторите." >&2
    exit 1
  fi
  echo "NodeRoost: ставлю Tailscale через Homebrew…"
  if [ "$(uname -m)" = x86_64 ]; then
    echo "  Для Mac на Intel готовой сборки больше нет: Homebrew соберет клиент сам, это 15-20 минут."
  fi
  # Команду запускают через sudo, а Homebrew под root работать отказывается:
  # ставим от имени того, кто ее набрал.
  if [ "$(id -u)" != 0 ]; then
    brew install tailscale
  elif [ -n "$SUDO_USER" ] && [ "$SUDO_USER" != root ]; then
    sudo -H -u "$SUDO_USER" brew install tailscale
  else
    echo "NodeRoost: Homebrew не работает под root — выполните «brew install tailscale» обычным пользователем и повторите." >&2
    exit 1
  fi
  sudo brew services start tailscale
  sleep 2
elif command -v brew >/dev/null 2>&1 && tailscale status 2>&1 | grep -q "failed to connect"; then
  # клиент стоит, а служба остановлена (см. linux-шаблон)
  echo "NodeRoost: служба tailscaled остановлена - запускаю."
  sudo brew services start tailscale || true
  sleep 2
fi
@@CAROOT@@

# --reset обязателен: если на машине уже стояли какие-то настройки Tailscale
# (например --exit-node-allow-lan-access от прошлого выхода через шлюз),
# `tailscale up` отказывается их менять — «requires mentioning all non-default
# flags» — и подключение падает. Мы задаём состояние ноды целиком, поэтому
# сбрасываем прежнее.
# Машина могла быть привязана к ДРУГОМУ control-серверу (переезд с другой панели
# или из чужого тайлнета). Tailscale в этом случае отказывается менять сервер и
# просит --force-reauth — раньше скрипт просто падал с его английской строкой.
# Пробуем как обычно, а на этом отказе переспрашиваем с force-reauth, сказав почему.
no_tun() { return 1; }
@@UP@@rm -f "$NRTMP/nr-up.err"
# Докладываем то, ЧТО ЕСТЬ, а не то, что просили. На машине, уже подключённой к
# этой сети, `tailscale up` возвращает 0 при любом ключе — ключ ей не нужен, и
# скрипт с просроченным ключом бодро писал «нода подключена», хотя в панели не
# появлялось ничего.
#
# Спрашиваем DNSName, а не HostName: первое выдаёт control-сервер (это и есть имя
# записи в панели), второе — то, как машина назвала себя сама, и оно совпадёт с
# запрошенным всегда, даже когда никакой новой ноды не завелось.
# Читаем не сразу: сведения о себе на ноде обновляются через секунду-другую
# после регистрации, и первый же ответ показывал прежние имя и адрес.
REAL=""; ADDR=""
i=0
while [ $i -lt 10 ]; do
    REAL="$(tailscale status --json 2>/dev/null | sed -n 's/.*"DNSName" *: *"\([^".]*\)\..*/\1/p' | head -1)"
    ADDR="$(tailscale ip -4 2>/dev/null | head -1)"
    [ "$REAL" = "$NAME" ] && break
    i=$((i + 1))
    sleep 1
done
if [ -z "$REAL" ]; then
    echo "NodeRoost: подключение не подтвердилось — проверьте 'tailscale status'." >&2
    exit 1
fi
if [ "$REAL" != "$NAME" ]; then
    # headscale дает занятому имени номер: это не прежняя запись этой машины
    case "$REAL" in
      "$NAME"-[0-9]*)
        echo "NodeRoost: имя \"$NAME\" в сети уже занято, эта машина записана как \"$REAL\" ($ADDR)."
        echo "Переименовать её можно в панели.";;
      *)
        echo "NodeRoost: машина уже была в этой сети как \"$REAL\" ($ADDR) — использована её запись."
        echo "Панель переименует её в \"$NAME\" в течение минуты, если это имя свободно.";;
    esac
else
    echo "NodeRoost: нода \"$REAL\" подключена ($ADDR)."
fi
}
"""

# --- Android (скрипта/CLI нет — только приложение из Google Play, вручную) ---
_ANDROID_INSTRUCTIONS = r"""NodeRoost — подключение Android к тайлнету.
У Tailscale на Android нет скрипта/CLI, только приложение — сделайте вручную:

1. Установите «Tailscale» из Google Play и откройте.
2. На экране входа нажмите «⋮» (три точки вверху) →
   «Use an alternate server» / «Использовать другой сервер».
3. Адрес сервера входа:
      @@LOGIN@@
4. Нажмите вход. Если приложение попросит ключ авторизации — введите
   одноразовый ключ:
      @@KEY@@
   (если ключ не спрашивают — вход интерактивный, подтвердите на открывшейся
   странице; ключ действует ограниченное время.)
5. Разрешите VPN-профиль. Устройство «@@NAME@@» появится в панели.
@@CAROOT@@"""

# --- корень своей CA прямо в скрипте подключения ---
# Зачем инлайном, а не скачиванием: скрипт подключения намеренно не ходит в
# панель (нода знает только control-сервер), и заводить ей туда дорогу ради
# одного файла — менять свойство системы ради удобства. PEM не секрет.
# Зачем вообще при подключении, если то же делает агент: агента на ноутбуке и
# телефоне не будет никогда, а на сервере он появится минутой позже — «сразу»
# значит сразу.
_CA_LINUX = """
# NodeRoost: сертификат CA панели в доверенные — чтобы имена внутри сети
# открывались без ругани. Убрать: rm .../noderoost-ca.crt + update-ca-*
CA_FAIL=""
# Сорвется обновление хранилища - агент ноды повторит его сам.
rm -f /lib65/noderoost-agent/ca-checked 2>/dev/null || true
cat > "$NRTMP/noderoost-ca.crt" <<'NRCAEOF'
@@CAPEM@@NRCAEOF
if [ -d /usr/local/share/ca-certificates ]; then
  install -m644 "$NRTMP/noderoost-ca.crt" /usr/local/share/ca-certificates/noderoost-ca.crt
  update-ca-certificates >/dev/null 2>&1 || CA_FAIL=1
elif [ -d /etc/pki/ca-trust/source/anchors ]; then
  install -m644 "$NRTMP/noderoost-ca.crt" /etc/pki/ca-trust/source/anchors/noderoost-ca.crt
  update-ca-trust extract >/dev/null 2>&1 || CA_FAIL=1
elif [ -d /etc/pki/trust/anchors ]; then  # openSUSE
  install -m644 "$NRTMP/noderoost-ca.crt" /etc/pki/trust/anchors/noderoost-ca.crt
  update-ca-certificates >/dev/null 2>&1 || CA_FAIL=1
elif [ -d /etc/ca-certificates/trust-source/anchors ]; then  # Arch
  install -m644 "$NRTMP/noderoost-ca.crt" /etc/ca-certificates/trust-source/anchors/noderoost-ca.crt
  update-ca-trust extract >/dev/null 2>&1 || CA_FAIL=1
else
  CA_FAIL=1
  cp "$NRTMP/noderoost-ca.crt" ./noderoost-ca.crt 2>/dev/null || true
  echo "NodeRoost: не нашёл хранилище доверенных - сертификат лежит в ./noderoost-ca.crt, поставьте сами." >&2
fi
if [ -z "$CA_FAIL" ]; then echo "NodeRoost: сертификат CA панели добавлен в доверенные."
else echo "NodeRoost: сертификат CA панели НЕ добавлен в доверенные." >&2; fi
rm -f "$NRTMP/noderoost-ca.crt"
"""

_CA_WINDOWS = """
# NodeRoost: корень панели в доверенные (LocalMachine\\Root) — чтобы имена внутри
# сети открывались без ругани на сертификат.
$caPem = @'
@@CAPEM@@'@
$caFile = Join-Path $env:TEMP 'noderoost-ca.crt'
Set-Content -Path $caFile -Value $caPem -Encoding ascii
# Прежние корни панели убираем: выпущенный заново корень не отменяет старый, и
# в хранилище копились бы мёртвые «NodeRoost internal CA», которым машина всё
# ещё доверяет.
Get-ChildItem Cert:\\LocalMachine\\Root |
  Where-Object { $_.Subject -like '*NodeRoost internal CA*' } |
  Remove-Item -Force -ErrorAction SilentlyContinue
$caFail = $false
try {
  Import-Certificate -FilePath $caFile -CertStoreLocation Cert:\\LocalMachine\\Root | Out-Null
  Write-Host "NodeRoost: сертификат CA панели добавлен в доверенные."
} catch {
  & certutil -addstore -f Root $caFile | Out-Null
  $caFail = $LASTEXITCODE -ne 0
  if ($caFail) { Write-Host "NodeRoost: сертификат CA панели НЕ добавлен в доверенные." -ForegroundColor Red }
  else { Write-Host "NodeRoost: сертификат CA панели добавлен в доверенные (certutil)." }
}
Remove-Item $caFile -ErrorAction SilentlyContinue
"""

# macOS: системная связка ключей требует прав, поэтому sudo (пароль спросят).
_CA_MACOS = """
# NodeRoost: корень панели в доверенные — чтобы имена внутри сети открывались
# без ругани на сертификат. Понадобится пароль: связка ключей системная.
CA_FAIL=""
cat > "$NRTMP/noderoost-ca.crt" <<'NRCAEOF'
@@CAPEM@@NRCAEOF
# прежний корень панели убираем — иначе в связке копятся мёртвые
# (по отпечатку: по имени macOS удаляет, только если такой сертификат один)
for H in $(security find-certificate -a -Z -c "NodeRoost internal CA" \\
    /Library/Keychains/System.keychain 2>/dev/null | sed -n 's/^SHA-1 hash: *//p'); do
  sudo security delete-certificate -Z "$H" /Library/Keychains/System.keychain >/dev/null 2>&1 || true
done
# -p ssl -p basic: доверие только для TLS, не для подписи кода и почты
sudo security add-trusted-cert -d -r trustRoot -p ssl -p basic \\
  -k /Library/Keychains/System.keychain "$NRTMP/noderoost-ca.crt" \\
  && echo "NodeRoost: сертификат CA панели добавлен в доверенные." \\
  || { CA_FAIL=1; echo "NodeRoost: сертификат CA панели НЕ добавлен в доверенные." >&2; }
rm -f "$NRTMP/noderoost-ca.crt"
"""

_CA_ANDROID = """
6. Отдельно поставьте сертификат CA панели, иначе внутренние имена будут
   открываться с предупреждением: скачайте его в панели (раздел DNS → «Скачать
   сертификат»), перекиньте на телефон и поставьте через Настройки → Безопасность →
   Шифрование → Установить сертификат → Сертификат ЦС. Сверьте отпечаток с тем,
   что показывает панель. Учтите: приложения (не браузер) пользовательским
   корням по умолчанию не доверяют — это ограничение Android, не панели.
"""

_CA_BLOCKS = {
    "linux": _CA_LINUX,
    "windows": _CA_WINDOWS,
    "macos": _CA_MACOS,
    "android": _CA_ANDROID,
}


def ca_block(os_name: str, ca_pem: str) -> str:
    """Кусок скрипта, ставящий корень панели в доверенные (пусто — если корня нет)."""
    from app.ca import canonical_pem

    # Сырую строку из БД в heredoc не вставляем: только пересобранный PEM, в
    # котором не может оказаться ни маркера конца heredoc, ни строки '@.
    ca_pem = canonical_pem(ca_pem)
    if not ca_pem:
        return ""
    tpl = _CA_BLOCKS.get(os_name, _CA_LINUX)
    return tpl.replace("@@CAPEM@@", ca_pem)



_TEMPLATES = {
    "windows": _WINDOWS_TEMPLATE,
    "macos": _MACOS_TEMPLATE,
    "android": _ANDROID_INSTRUCTIONS,
    "linux": _LINUX_TEMPLATE,
}


def _fill(
    tpl: str,
    *,
    version: str,
    server_url: str,
    key: str,
    hostname: str,
    extra: str = "",
    pkgbase: str = "",
    caroot: str = "",
    own_hosts: str = "",
) -> str:
    return (
        tpl.replace("@@VER@@", version)
        .replace("@@LOGIN@@", server_url)
        .replace("@@KEY@@", key)
        .replace("@@NAME@@", hostname)
        .replace("@@CAROOT@@", caroot)
        .replace("@@OWNHOSTS@@", own_hosts)
        .replace("@@EXTRA@@", extra)
        # Корень новой панели к этому месту уже стоит в том же файле.
        .replace("@@AGENTCLEAN@@", CLEANUP if caroot else f"{CLEANUP}\n{CLEANUP_CA}")
        .replace("@@PKGBASE@@", pkgbase)
    )


def _own_hosts(server_url: str, aliases: str) -> str:
    """Имена control-сервера, нынешнее и прежние, списком для скрипта. Все, что не
    похоже на имя, отбрасываем: строка попадает в скрипт, который идет от root."""
    names = [n.split("://", 1)[-1].rstrip("/") for n in [server_url, *re.split(r"[\s,]+", aliases)]]
    return " ".join(dict.fromkeys(n for n in names if re.fullmatch(r"[A-Za-z0-9.-]+(:\d+)?", n)))


def build_script(
    os_name: str,
    settings: Settings,
    key: str,
    hostname: str,
    version: str | None = None,
    force_reauth: bool = False,
    ca_pem: str = "",
    kind: str = "",
) -> str:
    """version=None → пиновая из настроек. force_reauth — для переподключения
    (переоформить регистрацию под новым ключом → новый IP из текущего диапазона).
    Шлюзом выхода нода становится не здесь, а в своей карточке: флаг едет агенту,
    он анонсирует exit и закрепляет ip_forward. Решают это обычно не в минуту
    подключения, а когда уже понятно, зачем сервер нужен. Бинарь — с нашего мирора
    (server_url + /pkgs), при неудаче — с офиц. ca_pem — корень своей CA панели:
    он ставится в доверенные прямо здесь, чтобы имена внутри сети открывались
    без ругани с первой минуты, а не после похода по машинам с файлом.
    kind — кем машина станет в панели: Windows-сервер обязан быть в сети и тогда,
    когда в систему никто не вошел."""
    server_url = settings.headscale_server_url or "https://hs.example.com"
    pkgbase = server_url.rstrip("/") + "/pkgs"
    tpl = _TEMPLATES.get(os_name, _LINUX_TEMPLATE).replace("@@UP@@", _UP_SH)
    # --accept-routes по умолчанию: без него направления («кто → куда через ноду»
    # и полный туннель) молча не действуют на источнике — он игнорирует маршрут,
    # который панель раздаёт и одобряет, и трафик идёт напрямую. В headscale 0.29
    # netmap/маршруты фильтруются по ACL, поэтому нода получает ТОЛЬКО маршруты
    # тех направлений, где она источник, — лишнего не подхватит.
    # DNS меша получают ВСЕ ноды: панель раздаёт имена сети маршрутами их зон
    # (dns.nameservers.split), поэтому нода спрашивает у меша ровно свои имена, а
    # всё остальное — у собственного резолвера. Весь DNS уходит в меш только если
    # в разделе DNS заданы свои DNS-серверы; там об этом и предупреждаем, вместо
    # выбора у каждой ноды по отдельности.
    flags = ["--accept-routes"]
    # Не в общих флагах: скрипт добавляет его и сам, а повтор клиент отвергает, и
    # «Переподключить» падало, если нода уже заметила, что ее запись удалили.
    reauth = "--force-reauth" if force_reauth else ""
    if os_name == "windows" and reauth:
        reauth = f"'{reauth}'"
    tpl = tpl.replace("@@REAUTH@@", reauth)
    tpl = tpl.replace(
        "@@RESTART@@",
        "sudo brew services restart tailscale" if os_name == "macos" else "systemctl restart tailscaled",
    )
    tpl = tpl.replace("@@STAY@@", "'--unattended'" if kind == "server" else "")
    return _fill(
        tpl,
        version=version or settings.tailscale_version,
        server_url=server_url,
        key=key,
        hostname=hostname,
        extra=" ".join(flags),
        pkgbase=pkgbase,
        caroot=ca_block(os_name, ca_pem),
        own_hosts=_own_hosts(server_url, getattr(settings, "headscale_server_aliases", "")),
    )

# --- Установка сертификата CA одной командой (для машин, которые уже в сети) ---
# Ноды панель обслуживает сама, а вот ноутбук или телефон подключали руками — и
# раньше им доставалась инструкция «зайдите в связку ключей, найдите, поставьте».
# Это ровно та работа, которую панель должна брать на себя.
_CA_INSTALL_SH = """#!/bin/sh
# NodeRoost — поставить сертификат центра сертификации панели в доверенные.
# Запускать под root:  curl -fsSL <адрес> | sudo sh
# Все дальше - один блок: sh разбирает его целиком и только потом выполняет.
# Скрипт, который оборвался при скачивании, не выполнится наполовину.
{
set -e
if [ "$(id -u)" != "0" ]; then
  echo "NodeRoost: нужен root — повторите через sudo." >&2
  exit 1
fi
# блок сертификата пишет во временный каталог: без него "$NRTMP" пуст и файл
# ложился в корень файловой системы
NRTMP=$(mktemp -d)
trap 'rm -rf "$NRTMP"' EXIT
trap 'exit 130' INT TERM HUP
@@CABLOCK@@
[ -z "$CA_FAIL" ] || exit 1
echo "NodeRoost: отпечаток поставленного сертификата —"
echo "  @@FP@@"
echo "Сверьте его с тем, что показывает панель (раздел DNS)."
}
"""

_CA_INSTALL_PS1 = """# NodeRoost — поставить сертификат центра сертификации панели в доверенные.
# Запускать в PowerShell ОТ АДМИНИСТРАТОРА:  irm <адрес> | iex
& {
$ErrorActionPreference = 'Stop'
$admin = ([Security.Principal.WindowsPrincipal] `
  [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
  Write-Host "NodeRoost: нужен PowerShell ОТ АДМИНИСТРАТОРА." -ForegroundColor Red
  Write-Host "  Пуск -> «Windows PowerShell» -> правой кнопкой -> «Запуск от имени администратора»."
  return
}
@@CABLOCK@@
if ($caFail) { return }
Write-Host "NodeRoost: отпечаток поставленного сертификата -"
Write-Host "  @@FP@@"
Write-Host "Сверьте его с тем, что показывает панель (раздел DNS)."
}
"""


def ca_install_script(
    os_name: str, ca_pem: str, fingerprint: str, apple_pem: str = "", apple_fp: str = ""
) -> str:
    """Скрипт, который ставит сертификат CA панели на машину.

    Ставится тот же блок, что и при подключении ноды: прежние сертификаты панели
    снимаются, новый кладётся в системное хранилище. Отпечаток печатается в конце
    — сверить с панелью, иначе установка корня «на глаз» ничем не лучше отсутствия
    проверки вовсе.

    Команда для Linux и macOS одна, а сертификаты разные: apple_pem - см.
    ca.apple_variant.
    """
    block = ca_block("windows" if os_name == "windows" else os_name, ca_pem)
    if not block:
        return ""
    if os_name == "linux":
        block = (
            f'if [ "$(uname -s)" = "Darwin" ]; then\nFP="{apple_fp or fingerprint}"\n'
            f'{ca_block("macos", apple_pem or ca_pem)}\nelse\nFP="{fingerprint}"\n{block}\nfi'
        )
        fingerprint = "$FP"
    tpl = _CA_INSTALL_PS1 if os_name == "windows" else _CA_INSTALL_SH
    return tpl.replace("@@CABLOCK@@", block.strip("\n")).replace("@@FP@@", fingerprint)
