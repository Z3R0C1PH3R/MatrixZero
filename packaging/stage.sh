#!/usr/bin/env bash
set -euo pipefail

install -d "$STAGE$APP_INSTALL_DIR"
cp -a matrixzero "$STAGE$APP_INSTALL_DIR/matrixzero"
cp -a build/vendor "$STAGE$APP_INSTALL_DIR/vendor"
install -m 0644 LICENSE README.md "$STAGE$APP_INSTALL_DIR/"
find "$STAGE$APP_INSTALL_DIR" -name __pycache__ -prune -exec rm -rf {} +

tmp=$(mktemp)
cat >"$tmp" <<EOF
#!/bin/sh
export PYTHONPATH=$APP_INSTALL_DIR/vendor:$APP_INSTALL_DIR
exec /usr/bin/python3 -m matrixzero "\$@"
EOF
install -D -m 0755 "$tmp" "$STAGE$INSTALL_PREFIX/bin/$PKG_NAME"
rm -f "$tmp"
