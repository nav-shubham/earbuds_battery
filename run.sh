#!/usr/bin/env sh
cd "$(dirname "$0")" || exit 1
if command -v uvl >/dev/null 2>&1; then
    exec uvl run --python /usr/bin/python3 earbud_battery.py "$@"
fi
export UV_PROJECT_ENVIRONMENT=.venv-linux
exec uv run --python /usr/bin/python3 earbud_battery.py "$@"
