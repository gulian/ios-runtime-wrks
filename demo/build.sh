#!/bin/bash
# Build the demo app for the Simulator with nothing but swiftc, and lay out a payload around it.
#   demo/build.sh <payload directory>
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
payload=${1:?usage: demo/build.sh <payload directory>}
app="$payload/Demo.app"
rm -rf "$payload" && mkdir -p "$app"
arch=$(uname -m)
xcrun --sdk iphonesimulator swiftc -target "$arch-apple-ios17.0-simulator" -parse-as-library -O \
  "$here/Demo.swift" -o "$app/Demo"
cp "$here/Info.plist" "$app/Info.plist"
codesign --force --sign - --timestamp=none "$app"
cp "$here/manifest.json" "$payload/manifest.json"
echo "payload ready in $payload"
