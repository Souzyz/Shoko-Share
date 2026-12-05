"""Pruebas del empaquetado Windows (C10.6, commit 3). Estructurales y puras:
validan spec, build.ps1, pines, lanzadores, emisor de versión e inspector SIN
construir nada ni tocar la red. El build real se ejecuta y verifica aparte
con packaging/verificar_build.py.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from asuna import __version__

REPO = Path(__file__).resolve().parents[1]
PACKAGING = REPO / "packaging"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, PACKAGING / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestSpec:
    def _text(self) -> str:
        return (PACKAGING / "asuna.spec").read_text(encoding="utf-8")

    def test_dos_ejecutables_con_los_nombres_del_contrato(self) -> None:
        text = self._text()
        # autostart.resolve_gui_target exige ASUNA.exe hermano en el onedir.
        assert 'name="ASUNA"' in text
        assert 'name="asuna-consola"' in text
        assert "console=False" in text and "console=True" in text

    def test_icono_canonico_y_datos_del_paquete(self) -> None:
        text = self._text()
        assert "asuna.ico" in text
        assert 'collect_data_files("asuna")' in text
        assert 'collect_data_files("tzdata")' in text

    def test_sin_upx_sin_rutas_privadas(self) -> None:
        text = self._text()
        assert "upx=False" in text
        lowered = text.lower()
        assert "c:\\users" not in lowered and "usuario-ejemplo" not in lowered

    def test_version_desde_el_entorno_del_build(self) -> None:
        text = self._text()
        assert "ASUNA_VERSION_INFO_GUI" in text
        assert "ASUNA_VERSION_INFO_CONSOLA" in text

    def test_excluye_pruebas(self) -> None:
        assert re.search(r'excludes=\[.*"tests".*\]', self._text())


class TestBuildPs1:
    def _text(self) -> str:
        return (PACKAGING / "build.ps1").read_text(encoding="utf-8")

    def test_salida_fuera_del_repo_y_venv_aislado(self) -> None:
        text = self._text()
        assert "ASUNA_BUILD_C10_6" in text
        assert "USERPROFILE" in text
        assert "venv-build" in text
        assert "build-lock-win-py312.txt" in text

    def test_red_opt_in_y_negativa_antes_de_modificar(self) -> None:
        text = self._text()
        assert "[switch]$PermitirRed" in text  # default False de PowerShell
        assert "--no-index" in text and "$FuenteLocal" in text
        # La negativa por falta de red/fuente ocurre ANTES de crear el venv,
        # de instalar nada o de tocar el build existente.
        guardia = text.index("Red no autorizada")
        assert guardia < text.index("-m venv")
        assert guardia < text.index("Remove-Item -Recurse -Force $VenvBuild")
        assert guardia < text.index("-m PyInstaller")

    def test_venv_limpio_por_defecto_sin_reutilizacion(self) -> None:
        text = self._text()
        assert "Remove-Item -Recurse -Force $VenvBuild" in text
        # Ya no existe la reutilización silenciosa del venv previo.
        assert "if (-not (Test-Path $PyBuild))" not in text

    def test_resolucion_cerrada_sin_build_isolation(self) -> None:
        text = self._text()
        assert "--no-deps" in text
        assert "--no-build-isolation" in text
        assert "verificar_entorno_build.py" in text
        assert "emitir_manifiesto.py" in text

    def test_fail_closed_y_sin_efectos_del_sistema(self) -> None:
        text = self._text()
        assert '$ErrorActionPreference = "Stop"' in text
        lowered = text.lower()
        for prohibido in (
            "git push",
            "git tag",
            "compress-archive",
            "hkcu:",
            "hklm:",
            "start menu",
            "startup",
        ):
            assert prohibido not in lowered, f"build.ps1 contiene {prohibido!r}"

    def test_sin_rutas_privadas(self) -> None:
        lowered = self._text().lower()
        assert "c:\\users\\" not in lowered and "usuario-ejemplo" not in lowered


class TestPines:
    def test_pyinstaller_fijado_exacto(self) -> None:
        text = (PACKAGING / "requirements-build.txt").read_text(encoding="utf-8")
        lineas = [
            l.strip()
            for l in text.splitlines()
            if l.strip() and not l.strip().startswith("#")
        ]
        assert len(lineas) == 1
        assert re.fullmatch(r"pyinstaller==\d+\.\d+\.\d+", lineas[0])


def _lineas_lock() -> list[str]:
    text = (PACKAGING / "build-lock-win-py312.txt").read_text(encoding="utf-8")
    return [
        l.strip()
        for l in text.splitlines()
        if l.strip() and not l.strip().startswith("#")
    ]


class TestLock:
    def test_todo_pin_exacto_sin_rangos_ni_rutas(self) -> None:
        lineas = _lineas_lock()
        assert len(lineas) >= 40  # resolución completa, no un resumen
        for linea in lineas:
            assert re.fullmatch(r"[A-Za-z0-9_.\-]+==[A-Za-z0-9_.\-]+", linea), linea
        text = "\n".join(lineas)
        for prohibido in (">=", "<=", "~=", "!=", " @ ", "file:", "http:", "https:"):
            assert prohibido not in text

    def test_cubre_pyinstaller_hooks_backend_y_runtime(self) -> None:
        nombres = {l.split("==")[0].lower().replace("_", "-") for l in _lineas_lock()}
        for requerido in (
            "pyinstaller",
            "pyinstaller-hooks-contrib",
            "pefile",
            "altgraph",
            "pywin32-ctypes",
            "setuptools",  # backend real: el build usa --no-build-isolation
            "pyside6",
            "qasync",
            "cryptography",
            "openai",
            "tzdata",
        ):
            assert requerido in nombres, f"falta {requerido} en el lock"

    def test_no_fija_al_propio_asuna_ni_rutas_privadas(self) -> None:
        text = (PACKAGING / "build-lock-win-py312.txt").read_text(
            encoding="utf-8"
        )
        lowered = text.lower()
        assert "\nasuna==" not in lowered and "asuna @" not in lowered
        assert "c:\\users" not in lowered and "usuario-ejemplo" not in lowered

    def test_pin_de_requirements_coincide_con_el_lock(self) -> None:
        requirements = (PACKAGING / "requirements-build.txt").read_text(
            encoding="utf-8"
        )
        pin = next(
            l.strip()
            for l in requirements.splitlines()
            if l.strip() and not l.strip().startswith("#")
        )
        assert pin in _lineas_lock()


class TestVerificadorEntorno:
    def _module(self):  # noqa: ANN202
        return _load("verificar_entorno_build")

    LOCK = ["alfa==1.0", "Beta_Gamma==2.5", "setuptools==83.0.0"]

    def test_entorno_exacto_aceptado(self) -> None:
        modulo = self._module()
        freeze = ["alfa==1.0", "beta-gamma==2.5", "setuptools==83.0.0"]
        assert modulo.comparar(freeze, self.LOCK) == []

    def test_entorno_contaminado_rechazado(self) -> None:
        modulo = self._module()
        freeze = [
            "alfa==1.0",
            "beta-gamma==2.5",
            "setuptools==83.0.0",
            "intruso==9.9",
        ]
        problemas = modulo.comparar(freeze, self.LOCK)
        assert problemas == ["SOBRA intruso==9.9 (entorno contaminado)"]

    def test_mismatch_de_version_rechazado(self) -> None:
        modulo = self._module()
        freeze = ["alfa==1.1", "beta-gamma==2.5", "setuptools==83.0.0"]
        problemas = modulo.comparar(freeze, self.LOCK)
        assert problemas == ["VERSION alfa: entorno 1.1 != lock 1.0"]

    def test_paquete_faltante_rechazado(self) -> None:
        modulo = self._module()
        freeze = ["alfa==1.0", "setuptools==83.0.0"]
        assert modulo.comparar(freeze, self.LOCK) == ["FALTA beta-gamma==2.5"]

    def test_asuna_se_ignora_como_sujeto_del_build(self) -> None:
        modulo = self._module()
        freeze = [
            "alfa==1.0",
            "asuna @ file:///ruta/al/repo",
            "beta-gamma==2.5",
            "setuptools==83.0.0",
        ]
        assert modulo.comparar(freeze, self.LOCK) == []

    def test_linea_sin_pin_exacto_rechazada(self) -> None:
        modulo = self._module()
        with pytest.raises(ValueError):
            modulo.normalizar(["paquete>=1.0"])

    def test_lock_real_normaliza_completo(self) -> None:
        modulo = self._module()
        normalizado = modulo.normalizar(_lineas_lock())
        assert normalizado["pyinstaller"] and normalizado["setuptools"]


class TestManifiesto:
    def test_campos_hashes_y_sin_rutas_privadas(self, tmp_path: Path) -> None:
        import hashlib
        import json

        modulo = _load("emitir_manifiesto")
        dist = tmp_path / "dist"
        dist.mkdir()
        (dist / "ASUNA.exe").write_bytes(b"gui-falso")
        (dist / "asuna-consola.exe").write_bytes(b"consola-falsa")
        manifiesto = modulo.construir_manifiesto(
            commit="a" * 40,
            version=__version__,
            python_version="3.12.10",
            dependencias=["alfa==1.0", "# comentario", "asuna @ file:///x"],
            dist=dist,
            repo=REPO,
        )
        assert manifiesto["commit"] == "a" * 40
        assert manifiesto["version"] == __version__
        assert manifiesto["python"] == "3.12.10"
        assert manifiesto["dependencias"] == ["alfa==1.0"]  # asuna fuera
        assert manifiesto["ejecutables"]["ASUNA.exe"]["sha256"] == (
            hashlib.sha256(b"gui-falso").hexdigest()
        )
        # Hash del maestro normal aprobado, registrado con ruta RELATIVA.
        assert manifiesto["assets"][
            "packaging/iconos/asuna_icono_normal_1254.png"
        ] == (
            "839a14936588b666254ffddffd358cf437244716abe36e24888faa29c6dabdaa"
        )
        # Los nueve derivados + estados quedan registrados.
        derivados = [
            k for k in manifiesto["assets"] if "assets/iconos/" in k
        ]
        assert len(derivados) == 11
        serializado = json.dumps(manifiesto, sort_keys=True).lower()
        assert "c:\\\\users" not in serializado and "usuario-ejemplo" not in serializado


class TestLanzadores:
    def test_scripts_delgados_sin_qt_directo(self) -> None:
        for name in ("lanzador_gui.py", "lanzador_consola.py"):
            text = (PACKAGING / name).read_text(encoding="utf-8")
            assert "PySide6" not in text
            assert "launcher" in text


class TestEmisorDeVersion:
    def test_emite_desde_la_fuente_unica(self, tmp_path: Path) -> None:
        module = _load("emitir_version_info")
        salida = tmp_path / "version_gui.txt"
        assert (
            module.main(["--nombre", "ASUNA.exe", "--salida", str(salida)]) == 0
        )
        text = salida.read_text(encoding="utf-8")
        assert f"StringStruct('FileVersion', '{__version__}')" in text
        assert f"StringStruct('ProductVersion', '{__version__}')" in text
        assert "StringStruct('OriginalFilename', 'ASUNA.exe')" in text
        partes = tuple(int(p) for p in __version__.split("."))
        assert f"filevers={partes + (0,)}" in text

    def test_render_completa_a_cuatro_componentes(self) -> None:
        module = _load("emitir_version_info")
        assert "filevers=(1, 2, 3, 0)" in module.render("1.2.3", "x.exe")


class TestInspector:
    def test_clasificacion_de_prohibidos(self, tmp_path: Path) -> None:
        module = _load("verificar_build")
        dist = tmp_path / "dist"
        prohibidos = (
            "algo/.env",
            "asuna.sqlite3",
            "x/base.db",
            "y/asuna.log",
            "z/data/archivo.bin",
            "w/tests/test_x.py",
            "clave.key",
            "privada.pem",
            "certifi/privada.pem",  # solo cacert.pem está exento bajo certifi
            "asuna/persona/max/limites.md",
        )
        permitidos = (
            "ASUNA.exe",
            "_internal/asuna/interfaces/desktop/assets/asuna.ico",
            "_internal/asuna/config/defaults.yaml",
            "_internal/asuna/persona/factory/limites.md",
            "_internal/asuna/storage/migrations/0001_x.sql",
            # Bundle PÚBLICO de CAs raíz de certifi (TLS); sin claves privadas.
            "_internal/certifi/cacert.pem",
        )
        for relative in prohibidos:
            path = dist / relative
            assert module.es_prohibido(path, dist) is not None, relative
        for relative in permitidos:
            path = dist / relative
            assert module.es_prohibido(path, dist) is None, relative

    def test_version_del_repo_coincide_con_el_paquete(self) -> None:
        module = _load("verificar_build")
        assert module.version_del_repo() == __version__

    def test_frame_png_256_es_el_del_ico_canonico(self) -> None:
        module = _load("verificar_build")
        frame = module.frame_png_256()
        assert frame.startswith(b"\x89PNG\r\n\x1a\n")
        # El frame es exactamente el PNG de 256 committeado en los assets.
        expected = (
            REPO
            / "src"
            / "asuna"
            / "interfaces"
            / "desktop"
            / "assets"
            / "iconos"
            / "asuna_icono_normal_256.png"
        ).read_bytes()
        assert frame == expected

    def test_inspector_sin_rutas_privadas(self) -> None:
        lowered = (PACKAGING / "verificar_build.py").read_text(
            encoding="utf-8"
        ).lower()
        assert "c:\\users\\" not in lowered and "usuario-ejemplo" not in lowered

    def test_inspector_detecta_falta_de_ejecutables(self, tmp_path: Path) -> None:
        module = _load("verificar_build")
        problemas = module.inspeccionar(tmp_path, lanzar=False)
        assert any("ASUNA.exe" in p for p in problemas)


class TestEscanerDeCredenciales:
    def _module(self):  # noqa: ANN202
        return _load("verificar_build")

    def test_detecta_todas_las_categorias(self) -> None:
        modulo = self._module()
        # Los literales van PARTIDOS para que este propio archivo jamás
        # contenga una secuencia contigua que dispare el escáner.
        casos = {
            "clave-privada-pem": b"-----BEGIN RSA " + b"PRIVATE KEY-----\nMII...",
            "token-openai": b"api_key = 'sk-" + b"A1b2C3d4E5f6G7h8I9j0xy" + b"'",
            "token-aws": b"key=AKIA" + b"ABCDEFGHIJKLMNOP",
            "token-github": b"ghp_" + b"a" * 36,
            "token-slack": b"xoxb-" + b"1234567890-abcdef",
        }
        for categoria, data in casos.items():
            assert modulo.escanear_credenciales(data) == [categoria], categoria

    def test_contenido_limpio_y_certificado_publico_pasan(self) -> None:
        modulo = self._module()
        assert modulo.escanear_credenciales(b"texto normal sin nada") == []
        # Un certificado PÚBLICO (cacert.pem) no es una clave privada.
        assert modulo.escanear_credenciales(
            b"-----BEGIN " + b"CERTIFICATE-----\nMIIC..."
        ) == []

    def test_mensaje_seguro_sin_contenido(self) -> None:
        modulo = self._module()
        mensaje = modulo.problema_credencial("x/archivo.py", "token-openai")
        assert mensaje == "x/archivo.py: posible token-openai (contenido no mostrado)"
        assert "sk-" not in mensaje

    def test_excepciones_explicitas_son_solo_las_trampas(self) -> None:
        modulo = self._module()
        assert modulo.EXCEPCIONES_CONTENIDO == {
            ("tests/test_memory_privacy.py", "token-openai"),
            ("tests/test_working_memory.py", "token-openai"),
        }

    def test_excepciones_de_dist_son_solo_el_parser_tls_de_qt(self) -> None:
        modulo = self._module()
        assert modulo.EXCEPCIONES_CONTENIDO_DIST == {
            ("_internal/PySide6/Qt6Network.dll", "clave-privada-pem"),
            (
                "_internal/PySide6/plugins/tls/qopensslbackend.dll",
                "clave-privada-pem",
            ),
            (
                "_internal/PySide6/plugins/tls/qschannelbackend.dll",
                "clave-privada-pem",
            ),
        }

    def test_filtro_de_dist_en_ambos_sentidos(self) -> None:
        modulo = self._module()
        marcador = b"-----BEGIN RSA " + b"PRIVATE KEY-----"
        # Ruta exenta con el marcador del parser: sin problema.
        assert modulo.credenciales_en_dist(
            "_internal/PySide6/Qt6Network.dll", marcador
        ) == []
        # La MISMA firma en cualquier otra ruta sigue siendo un hallazgo.
        problemas = modulo.credenciales_en_dist(
            "_internal/otra.dll", marcador
        )
        assert problemas == [
            "_internal/otra.dll: posible clave-privada-pem (contenido no mostrado)"
        ]
        # Y una categoría distinta en una ruta exenta tampoco se perdona.
        token = b"sk-" + b"A1b2C3d4E5f6G7h8I9j0xy"
        assert modulo.credenciales_en_dist(
            "_internal/PySide6/Qt6Network.dll", token
        ) == [
            "_internal/PySide6/Qt6Network.dll: posible token-openai "
            "(contenido no mostrado)"
        ]

    def test_fuentes_rastreadas_reales_limpias(self) -> None:
        # Escaneo REAL del repositorio: todo hallazgo debe estar en la lista
        # de excepciones explícitas (las trampas de los tests de privacidad).
        modulo = self._module()
        assert modulo.inspeccionar_fuentes(REPO) == []


class TestVersionesDiferenciadas:
    def _module(self):  # noqa: ANN202
        return _load("verificar_build")

    def test_version_pe_sintetica(self) -> None:
        modulo = self._module()
        data = (
            b"relleno"
            + "ProductVersion".encode("utf-16-le")
            + b"\x00\x00"
            + "9.8.7".encode("utf-16-le")
            + b"\x00\x00resto"
        )
        assert modulo.version_pe(data) == "9.8.7"

    def test_version_pe_ausente(self) -> None:
        modulo = self._module()
        assert modulo.version_pe(b"sin recurso de version") is None

    def test_tooltip_ui_versionado_en_la_fuente(self) -> None:
        modulo = self._module()
        assert modulo.tooltip_ui_versionado(REPO) is True
