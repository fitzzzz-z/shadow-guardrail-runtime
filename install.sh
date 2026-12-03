#!/bin/sh
# Create the project-local environment using only the standard library.
set -eu
root=$(CDPATH='' cd -P -- "$(dirname -- "$0")" && pwd)
venv="$root/.venv"
marker="$venv/.runtime-owner"
owner=shadow-guardrail-venv-v1
umask 077

validate_venv() {
    "$venv/bin/python" -I -B -c '
import pathlib, sqlite3, sys
expected = pathlib.Path(sys.argv[1]).resolve()
if sys.version_info < (3, 9) or pathlib.Path(sys.prefix).resolve() != expected or sys.prefix == sys.base_prefix:
    sys.exit("Invalid project-local Python 3.9+ environment")
for item in sys.path:
    path = pathlib.Path(item).resolve()
    if any(part in {"site-packages", "dist-packages"} for part in path.parts) and not path.is_relative_to(expected):
        sys.exit(f"Detected external packages: {path}")
print(f"Python {sys.version.split()[0]} | SQLite {sqlite3.sqlite_version} | venv {expected}")
' "$venv"
}

if [ -L "$venv" ]; then
    echo "拒绝使用符号链接 .venv" >&2
    exit 1
fi
if [ -e "$venv" ]; then
    if [ ! -f "$marker" ] || [ "$(cat "$marker")" != "$owner" ]; then
        echo ".venv 已存在，缺少本项目安装标识。请选择干净目录。" >&2
        exit 1
    fi
    validate_venv
    exec "$venv/bin/python" -E -s -B "$root/run.py" "$@"
fi

compatible() {
    "$1" -I -B -c 'import sqlite3, sys, venv; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1
}

if [ -n "${TRADE_PYTHON:-}" ]; then
    python_bin=$TRADE_PYTHON
    if ! compatible "$python_bin"; then
        echo 'TRADE_PYTHON 需指向含 sqlite3、venv 的 Python 3.9+。' >&2
        exit 1
    fi
else
    python_bin=''
    # Use normal command-line and standard CPython distribution locations.
    for candidate in python3 python3.14 python3.13 python3.12 python3.11 \
        /opt/homebrew/bin/python3 /usr/local/bin/python3 \
        /Library/Frameworks/Python.framework/Versions/Current/bin/python3; do
        if [ -n "$candidate" ] && compatible "$candidate"; then
            python_bin=$candidate
            break
        fi
    done
    if [ -z "$python_bin" ]; then
        echo '需要含 sqlite3、venv 的 Python 3.9+。可设置 TRADE_PYTHON=/path/to/python 后重试。' >&2
        exit 1
    fi
fi

# mkdir is exclusive; roll back only the directory created by this invocation.
mkdir "$venv"
trap 'rm -rf -- "$venv"' EXIT
trap 'exit 1' HUP INT TERM
"$python_bin" -I -B -m venv --without-pip "$venv"
validate_venv
echo "$owner" > "$marker"
trap - EXIT HUP INT TERM
exec "$venv/bin/python" -E -s -B "$root/run.py" "$@"
