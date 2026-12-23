param([ValidateSet('runtime','wizard','graphical','remove')][string]$Mode = 'wizard')
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$base = Join-Path $env:USERPROFILE '.local\share\codex-teamwork'
$dest = Join-Path $base 'cpython-3.13.18-x86_64-pc-windows-msvc'
$python = Join-Path $dest 'python.exe'
$installer = Join-Path $PSScriptRoot 'install.py'
$probe = 'import sys,sqlite3,venv,ssl,ensurepip; assert (3,13)<=sys.version_info[:2]<=(3,14) and sys.maxsize>2**32 and sys._is_gil_enabled() and ensurepip.version()'
if ($Mode -in @('wizard','graphical')) {
    $probe += '; import tkinter; tkinter.Tcl()'
}
if (-not (Test-Path -LiteralPath $python)) {
    if ($env:TEAMWORK_PRIVATE_PYTHON -ne '1') {
        foreach ($cli in @('py.exe','python.exe')) {
            if (-not (Get-Command $cli -ErrorAction SilentlyContinue)) { continue }
            $flags = @()
            if ($cli -eq 'py.exe') { $flags = @('-3') }
            & $cli @flags -IB -c $probe
            if ($LASTEXITCODE -eq 0) {
                & $cli @flags -IB -X utf8 $installer $Mode
                exit $LASTEXITCODE
            }
        }
    }
    $target = 'x86_64-pc-windows-msvc'
    $url = "https://releases.astral.sh/github/python-build-standalone/releases/download/20261215/cpython-3.13.18%2B20261215-$target-install_only_stripped.tar.gz"
    $tmp = Join-Path $base ([guid]::NewGuid().ToString())
    New-Item -ItemType Directory -Path $tmp -Force | Out-Null
    try {
        $archive = Join-Path $tmp 'python.tgz'
        Write-Host 'Downloading private Python 3.13 for Agent Teamwork...'
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $archive -TimeoutSec 300
        $pins = Get-Content -LiteralPath (Join-Path $root 'requirements.txt')
        $hash = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
        if ($pins -notcontains "# python-$target --hash=sha256:$hash") { throw 'Python checksum mismatch' }
        tar.exe -xzf $archive -C $tmp
        if ($LASTEXITCODE -ne 0) { throw 'Python extraction failed' }
        Move-Item -LiteralPath (Join-Path $tmp 'python') -Destination $dest
    } finally {
        Remove-Item -LiteralPath $tmp -Recurse -Force
    }
}
& $python -IB -X utf8 $installer $Mode
exit $LASTEXITCODE
