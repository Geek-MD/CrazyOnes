#!/usr/bin/env sh
set -eu

cd "$(dirname "$0")"
if ! command -v cargo >/dev/null 2>&1; then
    printf '%s\n' 'Install a stable Rust toolchain with Cargo before running setup.' >&2
    exit 1
fi

cargo build --release --locked
printf '%s\n' 'Run ./target/release/crazyones monitor or ./target/release/crazyones bot.'
