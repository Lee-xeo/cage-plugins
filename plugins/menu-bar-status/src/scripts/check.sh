#!/bin/bash
# Checks the rules that decide which session status files count, against the
# same Models.swift the app is built from. Needs only the Command Line Tools.
# An optional argument is a file holding real output of the status script.
set -euo pipefail

cd "$(dirname "$0")/.."
mkdir -p .build
swiftc -O -parse-as-library \
    Sources/CageBar/Models.swift Sources/CageBar/Format.swift Tests/StatusParsingCheck.swift \
    -o .build/status-parsing-check
.build/status-parsing-check "$@"
