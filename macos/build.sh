#!/usr/bin/env bash
# Build dist/Scout.app and dist/Scout.dmg. Run on an Apple silicon Mac with uv
# and Xcode's command line tools (`xcode-select --install`).
#
#   macos/build.sh             build both
#   macos/build.sh --install   build the app and put it in /Applications
#
# The app carries its own Python and packages, so whoever receives it installs
# nothing. Only files committed to git go in: never a .env, cookies or database.
set -euo pipefail
cd "$(dirname "$0")/.."

[[ "$(uname -sm)" == "Darwin arm64" ]] || { echo "Build this on an Apple silicon Mac." >&2; exit 1; }

VERSION=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
BUILD=$(git rev-list --count HEAD)
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
APP="$STAGE/Scout.app"
RES="$APP/Contents/Resources"
mkdir -p "$APP/Contents/MacOS" "$RES/app"

echo "▸ Python"
uv python install --quiet 3.12 --install-dir "$STAGE/py"
PY_HOME=$(find "$STAGE/py" -maxdepth 1 -type d -name 'cpython-3.12.*' | head -1)
mv "$PY_HOME" "$RES/python"
rm -rf "$RES/python"/{include,share} "$RES"/python/lib/{tcl*,tk*,itcl*,thread*} \
       "$RES"/python/lib/python3.12/{test,idlelib,tkinter,ensurepip,EXTERNALLY-MANAGED}

echo "▸ Packages"
uv export --quiet --frozen --no-dev --no-emit-project -o "$STAGE/requirements.txt" >/dev/null
uv pip install --quiet --python "$RES/python/bin/python3" -r "$STAGE/requirements.txt"
# Compiled up front with hash-based caches that Python never rewrites, since
# writing inside the bundle would break its signature.
"$RES/python/bin/python3" -m compileall -q -j 0 --invalidation-mode unchecked-hash \
  "$RES/python/lib" || true

echo "▸ Scout"
git archive HEAD scout .streamlit thesis.yaml seeds.yaml theses .env.example | tar -x -C "$RES/app"
git rev-parse HEAD > "$RES/app/BUILD"
"$RES/python/bin/python3" -m compileall -q --invalidation-mode unchecked-hash "$RES/app/scout"
cp macos/Scout.icns "$RES/Scout.icns"
swiftc -O -target arm64-apple-macos12.0 macos/Scout.swift -o "$APP/Contents/MacOS/Scout"
sed -e "s/@VERSION@/$VERSION/" -e "s/@BUILD@/$BUILD/" macos/Info.plist > "$APP/Contents/Info.plist"

echo "▸ Signing (ad hoc)"
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict "$APP"

rm -rf dist && mkdir dist
ditto "$APP" dist/Scout.app
if [[ "${1:-}" == "--install" ]]; then
  rm -rf /Applications/Scout.app
  ditto dist/Scout.app /Applications/Scout.app
  echo "✓ Installed /Applications/Scout.app"
  exit 0
fi

echo "▸ Disk image"
mkdir "$STAGE/dmg"
ditto dist/Scout.app "$STAGE/dmg/Scout.app"
ln -s /Applications "$STAGE/dmg/Applications"
cp "macos/Read me first.txt" "$STAGE/dmg/"
hdiutil create -quiet -volname Scout -srcfolder "$STAGE/dmg" -format UDZO -ov dist/Scout.dmg
du -sh dist/Scout.app dist/Scout.dmg
