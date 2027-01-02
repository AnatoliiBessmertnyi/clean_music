"""Кроссплатформенный запуск локальных проверок проекта.

Примеры:
    uv run python checks/run.py
    uv run python checks/run.py --release
    uv run python checks/run.py --no-tests
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


def _build_steps(
    repo_root: Path,
    *,
    release: bool,
    no_tests: bool,
) -> list[tuple[str, list[str]]]:
    py = sys.executable
    steps: list[tuple[str, list[str]]] = [
        ('ruff check', [py, '-m', 'ruff', 'check', '.']),
        ('ruff format --check', [py, '-m', 'ruff', 'format', '--check', '.']),
        ('mypy', [py, '-m', 'mypy', '.']),
        ('filesize', [py, str(repo_root / 'checks' / 'filesize.py')]),
    ]
    if not no_tests:
        pytest_cmd = [py, '-m', 'pytest', 'tests/']
        if release:
            pytest_cmd.extend(
                ['-rs', '--cov=.', '--cov-fail-under=80', '--cov-report=term-missing']
            )
        else:
            pytest_cmd.append('-q')
        steps.append(('pytest', pytest_cmd))
    return steps


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Запуск локальных проверок clean_music.',
    )
    parser.add_argument(
        '--release',
        action='store_true',
        help='Запустить pytest с -rs и проверкой покрытия >= 80%%.',
    )
    parser.add_argument(
        '--no-tests',
        action='store_true',
        help='Пропустить pytest и выполнить только статические проверки.',
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    repo_root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env.setdefault('QT_QPA_PLATFORM', 'offscreen')

    steps = _build_steps(repo_root, release=args.release, no_tests=args.no_tests)
    results: list[tuple[str, int]] = []
    overall = 0

    for name, cmd in steps:
        print(f'\n==> [{name}] {" ".join(cmd)}', flush=True)
        proc = subprocess.run(cmd, cwd=repo_root, env=env, check=False)
        results.append((name, proc.returncode))
        if proc.returncode != 0:
            overall = 1

    print('\n=== Сводка проверок ===')
    for name, code in results:
        status = 'OK  ' if code == 0 else 'FAIL'
        print(f'  [{status}] {name} (код {code})')

    return overall


if __name__ == '__main__':
    raise SystemExit(main())
