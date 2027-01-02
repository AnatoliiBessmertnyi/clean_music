#!/usr/bin/env bash
set -u

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || {
    echo "Ошибка: не удалось определить каталог скрипта." >&2
    exit 1
}
repo_root="$(cd -- "$script_dir/.." && pwd -P)" || {
    echo "Ошибка: не удалось перейти в корень репозитория." >&2
    exit 1
}
cd -- "$repo_root" || {
    echo "Ошибка: не удалось перейти в '$repo_root'." >&2
    exit 1
}

if ! command -v python >/dev/null 2>&1; then
    echo "Ошибка: интерпретатор 'python' не найден в PATH. Активируйте виртуальное окружение Python 3.13." >&2
    exit 1
fi

env_check_output="$(python - <<'PY'
import importlib.util
import sys

errors = []
if sys.version_info[:2] != (3, 13):
    errors.append(
        f"ожидается Python 3.13, обнаружен {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    )
if sys.prefix == sys.base_prefix:
    errors.append("не используется отдельное виртуальное окружение (sys.prefix == sys.base_prefix)")

for tool in ("pytest", "ruff", "mypy"):
    if importlib.util.find_spec(tool) is None:
        errors.append(f"не найден модуль '{tool}'")

if errors:
    for err in errors:
        print(f"Ошибка окружения: {err}")
    sys.exit(1)

print(f"Окружение OK: Python {sys.version.split()[0]}, prefix={sys.prefix}")
PY
)"
env_status=$?
echo "$env_check_output"
if [ "$env_status" -ne 0 ]; then
    echo "Проверки не запущены. Установите окружение вручную согласно README.md." >&2
    exit 1
fi

declare -a check_names=(
    "pytest"
    "ruff check"
    "ruff format --check"
    "mypy"
)
declare -a check_cmds=(
    "python -m pytest tests/ -v"
    "python -m ruff check ."
    "python -m ruff format --check ."
    "python -m mypy ."
)
declare -a check_codes=()
overall_status=0

for i in "${!check_names[@]}"; do
    name="${check_names[$i]}"
    cmd="${check_cmds[$i]}"
    echo ""
    echo "==> [$name] $cmd"
    $cmd
    rc=$?
    check_codes+=("$rc")
    if [ "$rc" -ne 0 ]; then
        overall_status=1
    fi
done

echo ""
echo "=== Сводка проверок ==="
for i in "${!check_names[@]}"; do
    name="${check_names[$i]}"
    rc="${check_codes[$i]}"
    if [ "$rc" -eq 0 ]; then
        echo "  [OK]   $name (код 0)"
    else
        echo "  [FAIL] $name (код $rc)"
    fi
done

exit "$overall_status"
