# Construcción REPRODUCIBLE del empaquetado Windows de ASUNA (C10.6).
#
# Reproducibilidad HONESTA: resolución cerrada (lock completo con
# transitivas, PyInstaller, hooks y backend), entradas idénticas y
# equivalencia funcional. PyInstaller no garantiza bytes idénticos.
#
# - RED OPT-IN: por defecto NO se toca la red. Sin -PermitirRed, exige una
#   fuente local explícita (-FuenteLocal <carpeta de wheels>) o FALLA antes
#   de modificar nada (ni el venv, ni el build existente).
# - Venv de build LIMPIO SIEMPRE: si existe, se elimina y se recrea; jamás
#   se reutiliza silenciosamente un entorno potencialmente contaminado.
# - Instalación EXACTA del lock con --no-deps (cero resolución) y del
#   paquete asuna con --no-deps --no-build-isolation (el backend setuptools
#   es el FIJADO en el lock, no uno descargado sin pin).
# - Tras instalar, el entorno se verifica contra el lock (mismatch = abortar).
# - Al final se emite un manifiesto (commit, versión, Python, dependencias
#   exactas, hashes de ejecutables y assets) junto al build.
# - Sin registro, ni carpeta de Inicio, ni accesos, ni ZIP, ni tag, ni push.
#
# Uso:  powershell -ExecutionPolicy Bypass -File packaging\build.ps1
#       [-Destino <carpeta>] [-Python <python base>] [-PermitirRed]
#       [-FuenteLocal <carpeta de wheels>]

param(
    [string]$Destino = (Join-Path $env:USERPROFILE "ASUNA_BUILD_C10_6"),
    [string]$Python = "",
    [switch]$PermitirRed,
    [string]$FuenteLocal = ""
)

$ErrorActionPreference = "Stop"
$RepoRaiz = Split-Path -Parent $PSScriptRoot
$Lock = Join-Path $PSScriptRoot "build-lock-win-py312.txt"

# --- Política de red: se decide ANTES de tocar cualquier cosa. -------------
if (-not $PermitirRed) {
    if ($FuenteLocal -eq "") {
        throw ("Red no autorizada: pasa -PermitirRed (con autorización del usuario) " +
               "o una fuente local de wheels con -FuenteLocal. No se modificó nada.")
    }
    if (-not (Test-Path $FuenteLocal)) {
        throw "La fuente local indicada no existe. No se modificó nada."
    }
}
$ArgsFuente = @()
if (-not $PermitirRed) {
    $ArgsFuente = @("--no-index", "--find-links", $FuenteLocal)
}

if ($Python -eq "") {
    $CandidatoVenv = Join-Path $RepoRaiz ".venv\Scripts\python.exe"
    if (Test-Path $CandidatoVenv) { $Python = $CandidatoVenv } else { $Python = "python" }
}

$VenvBuild = Join-Path $Destino "venv-build"
$PyBuild = Join-Path $VenvBuild "Scripts\python.exe"
$Trabajo = Join-Path $Destino "build"
$Dist = Join-Path $Destino "dist"

Write-Host "== ASUNA C10.6 build =="
Write-Host "Repositorio : $RepoRaiz"
Write-Host "Destino     : $Destino"
Write-Host "Red         : $(if ($PermitirRed) { 'AUTORIZADA' } else { "NO (fuente local: $FuenteLocal)" })"

# 1. Venv de build LIMPIO: sin reutilización silenciosa.
if (Test-Path $VenvBuild) {
    Write-Host "Eliminando venv de build previo (entorno limpio por defecto)."
    Remove-Item -Recurse -Force $VenvBuild
}
New-Item -ItemType Directory -Force $Destino | Out-Null
& $Python -m venv $VenvBuild
if ($LASTEXITCODE -ne 0) { throw "No se pudo crear el venv de build." }

# 2. Lock EXACTO sin resolución (transitivas, PyInstaller, hooks y backend).
& $PyBuild -m pip install --disable-pip-version-check --no-deps @ArgsFuente -r $Lock
if ($LASTEXITCODE -ne 0) { throw "No se pudo instalar el lock de build." }

# 3. El paquete asuna: sin resolución y SIN build isolation (backend fijado).
& $PyBuild -m pip install --disable-pip-version-check --no-deps --no-build-isolation @ArgsFuente $RepoRaiz
if ($LASTEXITCODE -ne 0) { throw "No se pudo instalar el paquete asuna." }

# 4. El entorno debe coincidir EXACTAMENTE con el lock (contaminación = fallo).
& $PyBuild (Join-Path $PSScriptRoot "verificar_entorno_build.py") --lock $Lock
if ($LASTEXITCODE -ne 0) { throw "El entorno de build no coincide con el lock." }

# 5. Recursos de versión de Windows desde la única fuente (asuna.__version__).
$VersionDir = Join-Path $Trabajo "version"
& $PyBuild (Join-Path $PSScriptRoot "emitir_version_info.py") --nombre "ASUNA.exe" --salida (Join-Path $VersionDir "version_gui.txt")
if ($LASTEXITCODE -ne 0) { throw "No se pudo emitir el recurso de versión (GUI)." }
& $PyBuild (Join-Path $PSScriptRoot "emitir_version_info.py") --nombre "asuna-consola.exe" --salida (Join-Path $VersionDir "version_consola.txt")
if ($LASTEXITCODE -ne 0) { throw "No se pudo emitir el recurso de versión (consola)." }
$env:ASUNA_VERSION_INFO_GUI = Join-Path $VersionDir "version_gui.txt"
$env:ASUNA_VERSION_INFO_CONSOLA = Join-Path $VersionDir "version_consola.txt"

# 6. PyInstaller con el spec VERSIONADO; trabajo y salida fuera del repo.
& $PyBuild -m PyInstaller --noconfirm --clean `
    --distpath $Dist --workpath $Trabajo `
    (Join-Path $PSScriptRoot "asuna.spec")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller falló." }

# 7. Manifiesto del build (commit, versión, Python, dependencias, hashes).
& $PyBuild (Join-Path $PSScriptRoot "emitir_manifiesto.py") --dist (Join-Path $Dist "ASUNA") --salida (Join-Path $Destino "manifiesto_build.json")
if ($LASTEXITCODE -ne 0) { throw "No se pudo emitir el manifiesto del build." }

Write-Host ""
Write-Host "Build listo en: $(Join-Path $Dist 'ASUNA')"
Write-Host "Manifiesto    : $(Join-Path $Destino 'manifiesto_build.json')"
Write-Host "Verifícalo con: python packaging\verificar_build.py --dist `"$(Join-Path $Dist 'ASUNA')`""
