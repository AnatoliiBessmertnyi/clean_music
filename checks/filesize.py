"""Контроль размера и базовой гигиены .py и .md файлов проекта.

Проверки:
1. Количество строк — раздельные пороги warn (код 0) и error (код 1).
2. Более 2 пустых строк подряд — warn.
3. Неразрешённые маркеры конфликта Git — error.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

MAX_BLANK_ROWS = 2

EXT_LIMITS: dict[str, tuple[int, int]] = {
    '.py': (900, 1400),
    '.md': (450, 800),
}

TEST_PY_LIMITS: tuple[int, int] = (1000, 1800)

FILE_LIMITS: dict[str, tuple[int, int]] = {
    'AGENTS.md': (280, 400),
    'README.md': (400, 600),
    'checks/filesize.py': (250, 400),
    'checks/run.py': (200, 350),
}

SKIP_DIRS = {
    '.venv',
    '.git',
    '.mypy_cache',
    '.ruff_cache',
    '.pytest_cache',
    '.pytest_cache_gui_win',
    'htmlcov',
    'build',
    'dist',
    'logs',
    '__pycache__',
}

_CONFLICT_MARKER_RE = re.compile(r'^(?:<{7}|={7}|>{7})(?:\s|$)')


@dataclass
class Issue:
    level: str  # 'warn' | 'error'
    message: str


@dataclass
class FileReport:
    rel: str
    issues: list[Issue] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(issue.level == 'error' for issue in self.issues)

    @property
    def has_warnings(self) -> bool:
        return any(issue.level == 'warn' for issue in self.issues)


def _read_lines(path: Path) -> list[str]:
    return path.read_text(encoding='utf-8', errors='ignore').splitlines()


def _get_limits(rel: str, ext: str) -> tuple[int, int]:
    if rel in FILE_LIMITS:
        return FILE_LIMITS[rel]
    if rel.startswith('tests/') and ext == '.py':
        return TEST_PY_LIMITS
    return EXT_LIMITS.get(ext, (0, 0))


def check_size(lines: list[str], warn: int, error: int) -> list[Issue]:
    count = len(lines)
    if error and count > error:
        return [
            Issue('error', f'{count} строк > error-порог {error} — пора разбивать файл')
        ]
    if warn and count > warn:
        return [Issue('warn', f'{count} строк > warn-порог {warn} — файл растёт')]
    return []


def check_blank_rows(lines: list[str]) -> list[Issue]:
    max_seq = cur = 0
    for line in lines:
        if line.strip() == '':
            cur += 1
            max_seq = max(max_seq, cur)
        else:
            cur = 0
    if max_seq > MAX_BLANK_ROWS:
        return [
            Issue(
                'warn',
                f'пустых строк подряд: {max_seq} (максимум {MAX_BLANK_ROWS})',
            )
        ]
    return []


def check_conflict_markers(lines: list[str], rel: str) -> list[Issue]:
    offenders = [
        idx
        for idx, line in enumerate(lines, 1)
        if _CONFLICT_MARKER_RE.match(line)
        and not (rel.endswith('.md') and line.startswith('==='))
    ]
    if not offenders:
        return []
    sample = ', '.join(str(idx) for idx in offenders[:5])
    tail = f' … и ещё {len(offenders) - 5}' if len(offenders) > 5 else ''
    return [Issue('error', f'маркеры конфликта Git (строки: {sample}{tail})')]


def collect_files(root: Path) -> list[Path]:
    result: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda _err: None):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        base = Path(dirpath)
        for filename in filenames:
            path = base / filename
            if path.suffix in EXT_LIMITS:
                result.append(path)
    return sorted(result)


def analyze(root: Path, path: Path) -> FileReport:
    rel = path.relative_to(root).as_posix()
    ext = path.suffix
    lines = _read_lines(path)
    warn_lim, error_lim = _get_limits(rel, ext)

    report = FileReport(rel)
    report.issues.extend(check_size(lines, warn_lim, error_lim))
    report.issues.extend(check_blank_rows(lines))
    report.issues.extend(check_conflict_markers(lines, rel))
    return report


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    files = collect_files(root)
    reports = [r for r in (analyze(root, p) for p in files) if r.issues]

    warn_reports = [r for r in reports if r.has_warnings and not r.has_errors]
    error_reports = [r for r in reports if r.has_errors]

    if warn_reports:
        print(f'Предупреждения ({len(warn_reports)} файл(ов)):')
        for report in warn_reports:
            print(f'  {report.rel}')
            for issue in report.issues:
                print(f'    [WARN] {issue.message}')
        print()

    if error_reports:
        print(f'Ошибки ({len(error_reports)} файл(ов)):')
        for report in error_reports:
            print(f'  {report.rel}')
            for issue in report.issues:
                tag = 'ERR' if issue.level == 'error' else 'WARN'
                print(f'    [{tag}] {issue.message}')
        print()
        return 1

    if not reports:
        print('OK filesize: все файлы в норме')
    else:
        print('OK filesize: ошибок нет (есть предупреждения)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
