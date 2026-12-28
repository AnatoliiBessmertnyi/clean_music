"""Build a portable Windows ZIP from the current committed sources."""

import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path


def main() -> None:
    if sysconfig.get_platform() != 'win-amd64':
        raise SystemExit('Build the package with Windows x64 Python.')

    root = Path(__file__).resolve().parents[1]
    revision = subprocess.check_output(
        ['git', 'rev-parse', '--verify', 'HEAD'], cwd=root, text=True
    ).strip()
    if subprocess.check_output(
        ['git', 'status', '--porcelain', '--untracked-files=normal'], cwd=root
    ):
        raise SystemExit(
            'Build requires a clean working tree, including untracked files.'
        )

    build = root / 'build' / 'windows-package'
    dist = root / 'dist' / 'windows-package'
    icon = root / 'assets' / 'fonotakt.ico'
    subprocess.run(
        [
            sys.executable,
            '-m',
            'PyInstaller',
            '--noconfirm',
            '--clean',
            '--onedir',
            '--windowed',
            '--noupx',
            '--icon',
            str(icon),
            '--add-data',
            f'{icon}:assets',
            '--add-data',
            f'{icon.parent / "icons"}:assets/icons',
            '--name',
            'clean_music',
            '--distpath',
            str(dist),
            '--workpath',
            str(build),
            '--specpath',
            str(build),
            str(root / 'cleanup_gui.py'),
        ],
        cwd=root,
        check=True,
    )
    bundle = dist / 'clean_music'
    shutil.copyfile(root / 'docs' / 'windows-package.md', bundle / 'README.md')
    (bundle / 'REVISION.txt').write_text(revision + '\n', encoding='ascii')
    archive = shutil.make_archive(
        str(dist / f'clean_music-windows-x64-{revision}'),
        'zip',
        root_dir=dist,
        base_dir=bundle.name,
    )
    sys.stdout.write(f'{archive}\n')


if __name__ == '__main__':
    main()
