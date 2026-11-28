"""Проверки терминального выбора и построчного протокола CLI."""

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

import interactor as ui
from user_settings import save_mode, settings_path


@pytest.mark.parametrize('preferred', [None, 'safe', 'deep', 'broken'])
@pytest.mark.parametrize('dry_run', [True, False])
@pytest.mark.parametrize('answer', ['', 'once', '1'])
def test_default_preserves_settings(
    answer: str, preferred: str | None, dry_run: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = settings_path()
    if preferred in ('safe', 'deep'):
        save_mode(path, 'safe' if preferred == 'safe' else 'deep')
    elif preferred:
        path.parent.mkdir(parents=True)
        path.write_bytes(b'broken')
    before = hashlib.sha256(path.read_bytes()).digest() if path.exists() else None
    answers = iter([answer])
    monkeypatch.setattr('builtins.input', lambda _: next(answers))
    choice = ui.choose_mode(ui.ConsoleInteractor(), dry_run=dry_run)
    assert choice and choice.mode == 'safe'
    assert not choice.remember
    assert (
        hashlib.sha256(path.read_bytes()).digest() if path.exists() else None
    ) == before


@pytest.mark.parametrize(
    'answers,action',
    [
        ('3\n3\n\x1b[B\n\n', 'cancel'),
        ('5\n', 'cancel'),
        ('4\n', 'remember_deep'),
        ('', 'cancel'),
        ('wrong\nCANCEL\n', 'cancel'),
        ('deep\ndeep\n', 'remember_deep'),
    ],
)
def test_piped_cli_records_decision(tmp_path: Path, answers: str, action: str) -> None:
    code = 'import main,sys; main.__file__=sys.argv.pop(1); main.main()'
    result = subprocess.run(
        [sys.executable, '-c', code, str(tmp_path / 'main.py'), '--dry-run'],
        input=answers,
        capture_output=True,
        encoding='utf8',
        timeout=10,
        env={**os.environ, 'PYTHONIOENCODING': 'utf8'},
    )
    assert result.returncode == 0, result.stderr
    [log] = (tmp_path / 'logs').glob('*.log')
    for text in (result.stdout, log.read_text(encoding='utf8')):
        assert '[1] Safe один раз' in text
        assert f'Выбор режима: {action}. Запуск: отмена.' in text
        assert '2/5 Укажите папку' not in text
    assert not settings_path().exists()


def test_pipe_preserves_next_answer(tmp_path: Path) -> None:
    folder = tmp_path / 'Case Sensitive'
    folder.mkdir()
    code = 'import main,sys; main.__file__=sys.argv.pop(1); main.main(); print(input())'
    result = subprocess.run(
        [sys.executable, '-c', code, str(tmp_path / 'main.py'), '--dry-run'],
        input=f'3\nrun\n"{folder}"\nNEXT ANSWER\n',
        capture_output=True,
        encoding='utf8',
        timeout=10,
        env={**os.environ, 'PYTHONIOENCODING': 'utf8'},
    )
    assert result.returncode == 0, result.stderr
    assert 'Найдено 0 аудиофайлов' in result.stdout
    assert result.stdout.rstrip().endswith('NEXT ANSWER')
    assert not settings_path().exists()


def test_default_dialog_and_report(tmp_path: Path) -> None:
    save_mode(settings_path(), 'deep')
    result = subprocess.run(
        [
            sys.executable,
            '-c',
            'import main,sys; main.__file__=sys.argv[1]; main.main()',
            str(tmp_path / 'main.py'),
        ],
        input='\n',
        capture_output=True,
        encoding='utf8',
        check=True,
        timeout=10,
        env={**os.environ, 'PYTHONIOENCODING': 'utf8'},
    )
    [log] = (tmp_path / 'logs').glob('*.log')
    report = log.read_text(encoding='utf8')
    assert "ОТВЕТ: ''" in report
    for text in (report, result.stdout):
        assert 'Сохранённое предпочтение: deep' in text
        assert 'Выбран вариант 1 по умолчанию' in text
        assert 'Выбран безопасный режим на один запуск' in text
        assert '2/5 Укажите папку' in text
        assert 'Точные дубли будут удалены безвозвратно' not in text
