#!/bin/sh
# Builds dist/archiveScrapers-<version>.zip from meta.json.
# Prism's "check for updates" downloads <update_directory><name>-<version>.zip,
# and update_directory points at dist/ on the main branch, so commit the zip.
set -e
cd "$(dirname "$0")/.."
v=$(python3 -c 'import json;print(json.load(open("meta.json"))["version"])')
rm -f "dist/archiveScrapers-$v.zip"
zip -qr "dist/archiveScrapers-$v.zip" meta.json README.md LICENSE providers providerModules -x '*__pycache__*'
echo "dist/archiveScrapers-$v.zip"
