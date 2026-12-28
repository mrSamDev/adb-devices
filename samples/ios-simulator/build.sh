#!/bin/sh
# Builds build/SampleApp.app for the simulator with swiftc, so no Xcode project is needed.
set -eu
cd "$(dirname "$0")"
app=build/SampleApp.app
rm -rf "$app"
mkdir -p "$app"
xcrun -sdk iphonesimulator swiftc -parse-as-library \
    -target "$(uname -m)-apple-ios17.0-simulator" App.swift -o "$app/SampleApp"
sdk="iphonesimulator$(xcrun -sdk iphonesimulator --show-sdk-version)"
sed "s/@SDK@/$sdk/" Info.plist > "$app/Info.plist"
codesign --force --sign - "$app"
