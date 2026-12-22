#!/bin/sh
# Install the host alert sender and the shared outbound address policy.
set -eu
cd "$(dirname "$0")/.."
if ! command -v python3 >/dev/null 2>&1; then
    apt-get update -qq </dev/null
    apt-get install -y -qq python3 </dev/null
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
