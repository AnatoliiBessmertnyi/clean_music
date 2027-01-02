"""Кроссплатформенный запуск локальных проверок проекта.

По умолчанию вывод компактный: одна строка на шаг при успехе, полный вывод
при ошибке. Для подробного вывода используйте флаг -v / --verbose.

Примеры:
    uv run python checks/run.py
    uv run python checks/run.py --release
    uv run python checks/run.py --no-tests
    uv run python checks/run.py -v
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

_WARN_COUNT_RE = re.compile(r'Предупреждения\s*\((\d+)\s+файл')


def _build_steps(
    repo_root: Path,
    *,
    release: bool,
    no_tests: bool,
    verbose: bool,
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
        if verbose:
            pytest_cmd.append('-v')
        else:
            pytest_cmd.extend(['-q', '--no-header', '--tb=short'])
        if release:
            cov_report = 'term-missing' if verbose else 'term'
            pytest_cmd.extend(
                [
                    '-rs',
                    '--cov=.',
                    '--cov-fail-under=80',
                    f'--cov-report={cov_report}',
                ]
            )
        steps.append(('pytest', pytest_cmd))
    return steps


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Запуск локальных проверок clean_music.',
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        '--release',
        action='store_true',
        help='Запустить pytest с -rs и проверкой покрытия >= 80%%.',
    )
    mode.add_argument(
        '--no-tests',
        action='store_true',
        help='Пропустить pytest и выполнить только статические проверки.',
    )
    parser.add_argument(
        '-v',
        '--verbose',
        action='store_true',
        help='Показывать полный вывод всех шагов.',
    )
    return parser.parse_args(argv)


def _format_success(
    name: str,
    stdout: str,
    stderr: str,
    *,
    release: bool,
) -> tuple[str, list[str]]:
    combined = '\n'.join(part for part in (stdout, stderr) if part.strip())
    lines = [line.strip() for line in combined.splitlines() if line.strip()]
    summary = lines[-1] if lines else 'без вывода'
    details: list[str] = []

    if name == 'filesize':
        match = _WARN_COUNT_RE.search(combined)
        if summary.startswith('OK filesize:'):
            summary = summary.removeprefix('OK filesize:').strip()
        if match:
            summary = f'{summary} ({match.group(1)} файл(ов))'
    elif name == 'pytest' and release:
        for line in lines:
            if (
                line.startswith('SKIPPED ')
                or line.startswith('TOTAL ')
                or line.startswith('Required test coverage')
            ):
                details.append(line)

    return summary, details


def _run_step(
    name: str,
    cmd: list[str],
    *,
    repo_root: Path,
    env: dict[str, str],
    release: bool,
    verbose: bool,
) -> int:
    if verbose:
        print(f'\n==> [{name}] {" ".join(cmd)}', flush=True)
        proc = subprocess.run(cmd, cwd=repo_root, env=env, check=False)
        return proc.returncode

    print(f'--> {name} ...', end=' ', flush=True)
    proc_cap = subprocess.run(
        cmd,
        cwd=repo_root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    if proc_cap.returncode == 0:
        summary, details = _format_success(
            name,
            proc_cap.stdout,
            proc_cap.stderr,
            release=release,
        )
        print(f'OK — {summary}')
        for line in details:
            print(f'    {line}')
    else:
        print(f'FAIL (код {proc_cap.returncode})')
        if proc_cap.stdout.strip():
            print(proc_cap.stdout.rstrip())
        if proc_cap.stderr.strip():
            print(proc_cap.stderr.rstrip())
    return proc_cap.returncode


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    repo_root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env.setdefault('QT_QPA_PLATFORM', 'offscreen')
    env.setdefault('PYTHONUTF8', '1')

    steps = _build_steps(
        repo_root,
        release=args.release,
        no_tests=args.no_tests,
        verbose=args.verbose,
    )
    results: list[tuple[str, int]] = []
    overall = 0

    for name, cmd in steps:
        code = _run_step(
            name,
            cmd,
            repo_root=repo_root,
            env=env,
            release=args.release,
            verbose=args.verbose,
        )
        results.append((name, code))
        if code != 0:
            overall = 1

    print('\n=== Сводка проверок ===')
    for name, code in results:
        status = 'OK  ' if code == 0 else 'FAIL'
        print(f'  [{status}] {name} (код {code})')

    return overall


if __name__ == '__main__':
    raise SystemExit(main())
