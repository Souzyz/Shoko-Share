# Script ESTATICO de inicio con Windows para ASUNA (C10.5).
# Recibe ruta, destino, working dir, descripcion (marcador) y argumentos como
# DATOS por el bloque param; nunca interpola codigo. Crea, lee o borra el
# acceso directo con WScript.Shell. Sin admin ni registro.

param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Write', 'Read', 'Delete')]
    [string]$Action,

    [Parameter(Mandatory = $true)]
    [string]$Path,

    [string]$Target = '',
    [string]$WorkingDirectory = '',
    [string]$Description = '',
    [string]$Arguments = ''
)

$ErrorActionPreference = 'Stop'

switch ($Action) {
    'Write' {
        $shell = New-Object -ComObject WScript.Shell
        $lnk = $shell.CreateShortcut($Path)
        $lnk.TargetPath = $Target
        $lnk.WorkingDirectory = $WorkingDirectory
        $lnk.Description = $Description
        $lnk.Arguments = $Arguments
        $lnk.Save()
    }
    'Read' {
        if (-not (Test-Path -LiteralPath $Path)) { exit 0 }
        $shell = New-Object -ComObject WScript.Shell
        $lnk = $shell.CreateShortcut($Path)
        Write-Output ("TARGET=" + $lnk.TargetPath)
        Write-Output ("DESCRIPTION=" + $lnk.Description)
        Write-Output ("WORKINGDIR=" + $lnk.WorkingDirectory)
    }
    'Delete' {
        if (-not (Test-Path -LiteralPath $Path)) { Write-Output 'MISSING'; exit 0 }
        # Re-validar JUSTO antes de borrar: cierra la ventana TOCTOU. Un acceso
        # cambiado tras la lectura de Python (marcador o destino distintos) NO
        # se borra.
        $shell = New-Object -ComObject WScript.Shell
        $lnk = $shell.CreateShortcut($Path)
        if (($lnk.Description -eq $Description) -and ($lnk.TargetPath -eq $Target)) {
            Remove-Item -LiteralPath $Path -Force
            Write-Output 'DELETED'
        }
        else {
            Write-Output 'LEFT_FOREIGN'
        }
    }
}
