#!/usr/bin/env bash
# Fetches the libraries Debian does not ship in a usable form. Run on an
# aarch64 machine with Python 3.13, e.g. the Cardputer Zero itself.
set -euo pipefail

PIP="${PIP:-python3 -m pip}"
rm -rf build/vendor
mkdir -p build/vendor
# Debian has nio 0.25 (libolm), no vodozemac, and pycryptodome only as Cryptodome.
$PIP install --quiet --no-deps --only-binary=:all: --target build/vendor \
    matrix-nio==0.26.0 vodozemac==0.10.0 pycryptodome==4.6.0 segno==1.6.6
rm -rf build/vendor/bin
find build/vendor -name __pycache__ -prune -exec rm -rf {} +
python3 -m compileall -q matrixzero
