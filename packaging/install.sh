#!/bin/sh
# Install Matrix Zero onto a Cardputer Zero. Run this on the device.
set -eu
ROOT="$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)"
APP="$HOME/.local/share/matrixzero"
mkdir -p "$APP"
rm -rf "$APP/app"
mkdir -p "$APP/app"
cp -a "$ROOT/matrixzero" "$APP/app/matrixzero"
cp "$ROOT/requirements.txt" "$APP/app/requirements.txt"
if [ ! -x "$APP/venv/bin/python" ]; then
    python3 -m venv "$APP/venv"
fi
"$APP/venv/bin/pip" install -U pip
"$APP/venv/bin/pip" install -r "$APP/app/requirements.txt"
cat > "$APP/run" << EOF
#!/bin/sh
cd "$APP/app"
exec "$APP/venv/bin/python" -m matrixzero "\$@"
EOF
chmod 755 "$APP/run"
if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
else
    SUDO="sudo"
fi
$SUDO install -d /usr/share/APPLaunch/applications /usr/share/APPLaunch/share/images
$SUDO cp "$ROOT/packaging/matrixzero.desktop" /usr/share/APPLaunch/applications/matrixzero.desktop
$SUDO cp "$ROOT/packaging/icon.png" /usr/share/APPLaunch/share/images/matrixzero.png
if command -v systemctl >/dev/null 2>&1; then
    systemctl --user restart APPLaunch.service >/dev/null 2>&1 || true
fi
echo "Installed. Open Matrix from the launcher, or run $APP/run"
