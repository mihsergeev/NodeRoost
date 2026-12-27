#!/bin/sh
# Install the host alert sender and the shared outbound address policy.
set -eu
cd "$(dirname "$0")/.."
if ! command -v python3 >/dev/null 2>&1; then
    apt-get update -qq </dev/null
    apt-get install -y -qq python3 </dev/null
fi
# Сторож и выгрузка бэкапов запускаются из cron, а в минимальных образах Ubuntu и
# Debian его нет: файлы в /etc/cron.d лежали, но ничего не работало.
if ! command -v cron >/dev/null 2>&1 && ! command -v crond >/dev/null 2>&1; then
    { apt-get update -qq && apt-get install -y -qq cron; } </dev/null >/dev/null 2>&1 || true
    systemctl enable --now cron >/dev/null 2>&1 || true
fi
if ! systemctl is-active --quiet cron 2>/dev/null && ! systemctl is-active --quiet crond 2>/dev/null; then
    echo "   ! cron is not running: the panel watchdog and the offsite backup will not start." >&2
    echo "     Install and enable it: apt-get install cron && systemctl enable --now cron" >&2
fi
target=/lib65/scripts/noderoost
install -d -m755 "$target"
# Рядом и переименованием: оборванная запись (кончилось место) оставила бы сторожа
# с обрезанным скриптом, и о падении панели он бы не сообщил.
put() {
    if install -m"$1" "$2" "$3.new" && mv -f "$3.new" "$3"; then return 0; fi
    rm -f "$3.new"
    return 1
}
put 644 backend/app/urlguard.py "$target/urlguard.py"
put 755 ops/send-host-alert.py "$target/send-host-alert.py"
