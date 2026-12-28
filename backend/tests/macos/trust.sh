#!/bin/bash
# Do macOS and iOS accept what the panel signs? Runs on a Mac with Xcode.
exec 2>&1
cd "$(dirname "$0")/../.." || exit 1
W=$(mktemp -d); BAD=0
mk() { python tests/macos/scripts.py "$@"; }
mk roots "$W"; for N in nas.lab www.example.com nas.google; do mk leaf "$W" $N; done
swiftc -o "$W/mac" tests/macos/trust.swift || exit 1
# want <0|1> <label> <command>
want() { local w=$1 l=$2 out; shift 2; out=$("$@"); [ $? = "$w" ] && l="ok    $l" || { l="WRONG $l"; BAD=1; }; echo "$l: $out"; }
check() {
  local on=$1; shift
  want 0 "$on, internal name" "$@" "$W/apple.pem" "$W/nas.lab.pem" nas.lab
  want 1 "$on, public name" "$@" "$W/apple.pem" "$W/www.example.com.pem" www.example.com
  want 1 "$on, big brand" "$@" "$W/apple.pem" "$W/nas.google.pem" nas.google
  echo "      $on, full root: $("$@" "$W/full.pem" "$W/nas.lab.pem" nas.lab)"
}
echo "macOS $(sw_vers -productVersion)"; check macOS "$W/mac"
ID=$(xcrun simctl list devices available -j | python -c '
import json, sys
print(next((d["udid"] for r, ds in sorted(json.load(sys.stdin)["devices"].items(), reverse=True) if "iOS" in r for d in ds if "iPhone" in d["name"]), ""))')
if [ -n "$ID" ] && xcrun -sdk iphonesimulator swiftc -target "$(uname -m)-apple-ios17.0-simulator" -o "$W/ios" tests/macos/trust.swift; then
  xcrun simctl boot "$ID"; xcrun simctl bootstatus "$ID" | tail -1
  echo "iOS $(xcrun simctl spawn "$ID" uname -r) $(xcrun simctl getenv "$ID" SIMULATOR_RUNTIME_VERSION)"
  check iOS xcrun simctl spawn "$ID" "$W/ios"
  xcrun simctl shutdown "$ID"
else echo "WRONG no iPhone simulator"; BAD=1; fi
exit $BAD
