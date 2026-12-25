$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$launcher = Join-Path $root 'scripts\start-ia-personal.cmd'
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw 'No se encontro el lanzador de IA Personal.'
}
$desktop = [Environment]::GetFolderPath('Desktop')
if (-not $desktop -or -not (Test-Path -LiteralPath $desktop -PathType Container)) {
    throw 'No se encontro el Escritorio del usuario.'
}
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut((Join-Path $desktop 'IA Personal.lnk'))
$shortcut.TargetPath = $launcher
$shortcut.WorkingDirectory = $root
$shortcut.Description = 'Iniciar IA Personal en el navegador local'
$shortcut.Save()
Write-Host 'Acceso directo IA Personal creado.'
