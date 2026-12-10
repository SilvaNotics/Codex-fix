$ErrorActionPreference = 'Stop'
$helper = Join-Path (Split-Path -Parent $PSScriptRoot) 'scripts\python-candidate.ps1'
. $helper

$uvHome = Join-Path $env:APPDATA 'uv\python'
$python = Get-ChildItem "$uvHome\cpython-*\python.exe" -ErrorAction SilentlyContinue |
    Select-Object -First 1 -ExpandProperty FullName
if (!$python) {
    $python = Get-Command python.exe -CommandType Application -All -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -notlike '*\Microsoft\WindowsApps\*' } |
        Select-Object -First 1 -ExpandProperty Source
}
if (!$python) { throw 'A Python interpreter is required for this test.' }

$preferenceBefore = $ErrorActionPreference
$accepted = Test-PythonCandidate -Executable $python -Code "raise RuntimeError('synthetic probe failure')"
if ($accepted) { throw 'A Python candidate that writes a traceback must be rejected.' }
if ($ErrorActionPreference -ne $preferenceBefore) { throw 'The caller error preference must be restored.' }
if (!(Test-PythonCandidate -Executable $python -Code 'import sys')) {
    throw 'A valid Python candidate must be accepted after a failed candidate probe.'
}

Write-Output 'Python candidate probe tests passed.'
