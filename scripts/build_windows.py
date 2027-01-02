"""Build a portable Windows ZIP from the current committed sources."""

import argparse
import hashlib
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_bundled_ffmpeg(ffmpeg_dir: Path, bundle: Path) -> None:
    target = bundle / 'ffmpeg'
    target.mkdir(parents=True, exist_ok=True)
    checksums: list[str] = []
    for name in ('ffmpeg.exe', 'ffprobe.exe'):
        source = ffmpeg_dir / name
        if not source.is_file():
            raise SystemExit(f'Missing {name} in {ffmpeg_dir}')
        destination = target / name
        shutil.copyfile(source, destination)
        checksums.append(f'{_sha256(destination)}  {name}')
    (target / 'SHA256SUMS.txt').write_text(
        '\n'.join(checksums) + '\n', encoding='ascii'
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--ffmpeg-dir',
        type=Path,
        default=None,
        help='Directory containing ffmpeg.exe and ffprobe.exe to bundle into clean_music/ffmpeg/.',
    )
    args = parser.parse_args()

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
    if args.ffmpeg_dir is not None:
        _copy_bundled_ffmpeg(args.ffmpeg_dir.resolve(), bundle)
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
