# Una entrada de uso diario enlazada al código actual. Sin descargas ni autostart.
param(
    [Parameter(Mandatory=$true)][string]$Avatar,
    [ValidateSet('', 'arzopa')][string]$Display = 'arzopa',
    [string]$Destination = (Join-Path $env:LOCALAPPDATA 'Programs\Shoko')
)
$ErrorActionPreference = 'Stop'
$RepoPath = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
$InstallPath = [IO.Path]::GetFullPath($Destination)
$AvatarPath = (Resolve-Path -LiteralPath $Avatar).Path
$CompilerPath = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$PythonPath = Join-Path $RepoPath '.venv\Scripts\python.exe'
$IconPath = Join-Path $RepoPath 'src\asuna\interfaces\desktop\assets\asuna.ico'
$Owner = 'Shoko-managed-live-v1'
$DesktopPath = [Environment]::GetFolderPath('Desktop')
$MenuPath = [Environment]::GetFolderPath('Programs')
$ShellLinks = New-Object -ComObject WScript.Shell
$Targets = @((Join-Path $DesktopPath 'Shoko.lnk'), (Join-Path $MenuPath 'Shoko.lnk'))
foreach ($Required in @($CompilerPath, $PythonPath, $IconPath, $AvatarPath)) {
    if (-not (Test-Path -LiteralPath $Required -PathType Leaf)) { throw "Falta un componente de Shoko: $Required" }
}
foreach ($Link in $Targets) {
    if ((Test-Path -LiteralPath $Link) -and $ShellLinks.CreateShortcut($Link).Description -ne $Owner) {
        throw "Ya existe un acceso Shoko no administrado por este instalador: $Link"
    }
}
$InstalledMarker = Join-Path $InstallPath 'installation.json'
if (Test-Path -LiteralPath (Join-Path $InstallPath 'Shoko.exe')) {
    if (-not (Test-Path -LiteralPath $InstalledMarker) -or
        (Get-Content -LiteralPath $InstalledMarker -Raw | ConvertFrom-Json).owner -ne $Owner) {
        throw 'Esa carpeta ya contiene otra instalación. No se sobrescribió.'
    }
}
New-Item -ItemType Directory -Path $InstallPath -Force | Out-Null
$RunId = (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 6)
$StagePath = Join-Path $InstallPath ('.staging-' + $RunId)
$BackupPath = Join-Path $InstallPath ('Respaldo\' + $RunId)
New-Item -ItemType Directory -Path $StagePath | Out-Null
New-Item -ItemType Directory -Path $BackupPath -Force | Out-Null
$StageExe = Join-Path $StagePath 'Shoko.exe'
$Config = @{ format=1; repo=$RepoPath; avatar=$AvatarPath; display=$Display }
$Config | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $StagePath 'runtime.json') -Encoding UTF8
& $CompilerPath /nologo /target:winexe /optimize+ /r:System.Web.Extensions.dll /r:System.Windows.Forms.dll "/win32icon:$IconPath" "/out:$StageExe" (Join-Path $PSScriptRoot 'ShokoBootstrap.cs')
if ($LASTEXITCODE -ne 0) { throw 'No se pudo preparar la entrada de Shoko. Los accesos anteriores se conservaron.' }
$CheckPath = Join-Path $StagePath 'check.json'
$Check = Start-Process -FilePath $StageExe -ArgumentList @('--check', ('"' + $CheckPath + '"')) -WindowStyle Hidden -Wait -PassThru
if ($Check.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $CheckPath) -or
    -not (Get-Content -LiteralPath $CheckPath -Raw | ConvertFrom-Json).ready) {
    throw 'La comprobación de la app no pasó. Los accesos anteriores se conservaron.'
}
# Copias de recuperación de los archivos administrados antes de reemplazarlos.
foreach ($Name in @('Shoko.exe', 'runtime.json', 'installation.json')) {
    $Current = Join-Path $InstallPath $Name
    if (Test-Path -LiteralPath $Current -PathType Leaf) { Copy-Item -LiteralPath $Current -Destination (Join-Path $BackupPath $Name) }
}
foreach ($Name in @('Shoko.exe', 'runtime.json')) {
    Copy-Item -LiteralPath (Join-Path $StagePath $Name) -Destination (Join-Path $InstallPath $Name) -Force
}
$AppExe = Join-Path $InstallPath 'Shoko.exe'
foreach ($Link in $Targets) {
    if (Test-Path -LiteralPath $Link) {
        $Label = if ($Link -eq $Targets[0]) { 'Desktop-Shoko.lnk' } else { 'Menu-Shoko.lnk' }
        Copy-Item -LiteralPath $Link -Destination (Join-Path $BackupPath $Label)
    }
    $Shortcut = $ShellLinks.CreateShortcut($Link)
    $Shortcut.TargetPath = $AppExe
    $Shortcut.Arguments = ''
    $Shortcut.WorkingDirectory = $RepoPath
    $Shortcut.IconLocation = $AppExe + ',0'
    $Shortcut.Description = $Owner
    $Shortcut.Save()
}
$Moved = @()
foreach ($Name in @('Shoko - ARZOPA.lnk', 'Shoko con Avatar.lnk', 'Shoko Studio.lnk')) {
    $Old = Join-Path $DesktopPath $Name
    if (Test-Path -LiteralPath $Old -PathType Leaf) {
        $Saved = Join-Path $BackupPath $Name
        Move-Item -LiteralPath $Old -Destination $Saved
        $Moved += @{ original=$Old; backup=$Saved }
    }
}
$Manifest = @{ owner=$Owner; installed_at=(Get-Date).ToString('o'); repo=$RepoPath;
    executable=$AppExe; sha256=(Get-FileHash -LiteralPath $AppExe -Algorithm SHA256).Hash;
    backup=$BackupPath; previous_shortcuts=$Moved; shortcuts=$Targets; update_mode='source-on-restart' }
$Manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $InstalledMarker -Encoding UTF8
Copy-Item -LiteralPath $CheckPath -Destination (Join-Path $BackupPath 'installation-check.json')
# El staging es nuestro y se acaba de crear. Verificar el destino absoluto antes
# de retirar sus archivos, sin seguir enlaces ni tocar otro árbol.
$ResolvedStage = (Resolve-Path -LiteralPath $StagePath).Path
$AllowedPrefix = $InstallPath.TrimEnd('\') + '\'
if ($ResolvedStage.StartsWith($AllowedPrefix, [StringComparison]::OrdinalIgnoreCase) -and
    (Split-Path -Leaf $ResolvedStage).StartsWith('.staging-') -and
    -not ((Get-Item -LiteralPath $ResolvedStage).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    Remove-Item -LiteralPath $ResolvedStage -Recurse -Force
} else { throw 'La limpieza del staging no pasó la comprobación de ubicación.' }
$Manifest | ConvertTo-Json -Depth 5
