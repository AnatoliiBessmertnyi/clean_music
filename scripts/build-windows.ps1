# Requires Windows x64, Git and uv.
param(
    [string]$Python = '3.14'
)

$ErrorActionPreference = 'Stop'
Push-Location (Join-Path $PSScriptRoot '..')
try {
    if ($env:OS -ne 'Windows_NT') {
        throw 'Build the portable package on Windows x64.'
    }

    $revision = git rev-parse --verify HEAD
    if ($LASTEXITCODE -ne 0) { throw 'Cannot determine the source revision.' }
    git diff --quiet HEAD --
    if ($LASTEXITCODE -ne 0) { throw 'Commit tracked changes before building.' }

    $build = Join-Path $PWD 'build\windows-package'
    $dist = Join-Path $PWD 'dist\windows-package'
    New-Item -ItemType Directory -Force -Path $build, $dist | Out-Null

    $uvOptions = @('run', '--isolated', '--locked', '--no-dev', '--python', $Python,
        '--with', 'pyinstaller==6.22.3')
    & uv @uvOptions python -c "import sys, sysconfig; sys.exit(sysconfig.get_platform() != 'win-amd64')"
    if ($LASTEXITCODE -ne 0) { throw 'An x64 Python interpreter is required.' }

    & uv @uvOptions python -m PyInstaller --noconfirm --clean --onedir --windowed --noupx `
        --name clean_music --distpath $dist --workpath $build --specpath $build `
        (Join-Path $PWD 'cleanup_gui.py')
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed.' }

    $bundle = Join-Path $dist 'clean_music'
    Copy-Item -LiteralPath 'docs/windows-package.md' -Destination (Join-Path $bundle 'README.md')
    Set-Content -LiteralPath (Join-Path $bundle 'REVISION.txt') -Value $revision -Encoding Ascii
    $zip = Join-Path $dist "clean_music-windows-x64-$revision.zip"
    Compress-Archive -LiteralPath $bundle -DestinationPath $zip -Force
    Get-FileHash -LiteralPath $zip -Algorithm SHA256
}
finally {
    Pop-Location
}
