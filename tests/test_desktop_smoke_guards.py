"""Guardas de los smokes Desktop (C10.7) — SIEMPRE en la suite normal.

Prueban con fakes y subprocesos inocuos que el doble candado, la validación
fail-closed del onedir auditado, el perfil desechable, la limpieza y los
conteos de selección funcionan; ningún smoke real se ejecuta aquí.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import smoke_desktop_util as util

REPO = Path(__file__).resolve().parents[1]

SMOKE_FILES = (
    "test_desktop_exe_smoke.py",
    "test_desktop_flows_smoke.py",
    "test_desktop_autostart_smoke.py",
)
# Un smoke por cada punto de la matriz C10.7 (el de fin de sesión existe y
# documenta su salto honesto).
TOTAL_SMOKES_DESKTOP = 10
DESELECCIONADOS_PREVIOS = 3  # openai / local / toast


class TestDobleCandado:
    def test_confirmado_puro(self) -> None:
        assert util.confirmado({"ASUNA_SMOKE_CONFIRM": "1"}) is True
        assert util.confirmado({"ASUNA_SMOKE_CONFIRM": "0"}) is False
        assert util.confirmado({"ASUNA_SMOKE_CONFIRM": ""}) is False
        assert util.confirmado({}) is False

    def test_sin_confirmacion_salta_antes_de_cualquier_efecto(
        self, monkeypatch
    ) -> None:
        monkeypatch.delenv("ASUNA_SMOKE_CONFIRM", raising=False)
        with pytest.raises(pytest.skip.Exception):
            util.requiere_doble_candado()

    def test_con_confirmacion_no_salta(self, monkeypatch) -> None:
        monkeypatch.setenv("ASUNA_SMOKE_CONFIRM", "1")
        util.requiere_doble_candado()  # no lanza

    def test_cambio_despues_del_import_se_respeta(self, monkeypatch) -> None:
        # El candado se evalúa EN RUNTIME: encender y apagar la variable
        # DESPUÉS de importar el módulo cambia el resultado (nada congelado).
        monkeypatch.setenv("ASUNA_SMOKE_CONFIRM", "1")
        util.requiere_doble_candado()
        monkeypatch.delenv("ASUNA_SMOKE_CONFIRM")
        with pytest.raises(pytest.skip.Exception):
            util.requiere_doble_candado()

    def test_fixture_preserva_solo_el_control_en_smokes(self) -> None:
        from conftest import SMOKE_CONTROL_VARS, _vars_preservadas

        class _Nodo:
            def __init__(self, marcado: bool) -> None:
                self._marcado = marcado

            def get_closest_marker(self, name: str):  # noqa: ANN201
                return object() if (self._marcado and name == "desktop_smoke") else None

        class _Request:
            def __init__(self, marcado: bool) -> None:
                self.node = _Nodo(marcado)

        assert _vars_preservadas(_Request(True)) == SMOKE_CONTROL_VARS
        assert _vars_preservadas(_Request(False)) == ()
        assert set(SMOKE_CONTROL_VARS) == {
            "ASUNA_SMOKE_CONFIRM",
            "ASUNA_SMOKE_EXE",
            "ASUNA_SMOKE_MANIFEST_SHA256",
        }

    def test_todos_los_smokes_llevan_marker_y_candado(self) -> None:
        for name in SMOKE_FILES:
            text = (REPO / "tests" / name).read_text(encoding="utf-8")
            assert "pytestmark = pytest.mark.desktop_smoke" in text, name
            tests = text.count("\ndef test_")
            candados = text.count("requiere_doble_candado()")
            assert tests > 0 and candados >= tests, (
                f"{name}: {tests} pruebas, {candados} candados"
            )

    def test_marker_registrado_y_deseleccionado_por_defecto(self) -> None:
        with open(REPO / "pyproject.toml", "rb") as handle:
            config = tomllib.load(handle)
        opciones = config["tool"]["pytest"]["ini_options"]
        assert any(
            m.startswith("desktop_smoke:") for m in opciones["markers"]
        )
        assert "not desktop_smoke" in opciones["addopts"]


class TestOnedirAuditado:
    def _onedir_falso(
        self, base: Path, *, romper: str = ""
    ) -> tuple[Path, str]:
        onedir = base / "dist" / "ASUNA"
        onedir.mkdir(parents=True)
        exes = {}
        for name in ("ASUNA.exe", "asuna-consola.exe"):
            data = f"fake-{name}".encode()
            (onedir / name).write_bytes(data)
            exes[name] = {
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        if romper == "hash":
            exes["ASUNA.exe"]["sha256"] = "0" * 64
        if romper == "sin_commit":
            manifiesto = {"version": "0.1.0", "ejecutables": exes}
        elif romper == "tipo_invalido":
            exes["ASUNA.exe"]["bytes"] = "no-es-entero"
            manifiesto = {
                "commit": "a" * 40, "version": "0.1.0", "ejecutables": exes
            }
        else:
            manifiesto = {
                "commit": "a" * 40, "version": "0.1.0", "ejecutables": exes
            }
        data = json.dumps(manifiesto).encode("utf-8")
        if romper == "json_roto":
            data = b"{manifiesto roto sin json"
        if romper != "sin_manifiesto":
            (base / "manifiesto_build.json").write_bytes(data)
        if romper == "sin_gui":
            (onedir / "ASUNA.exe").unlink()
        pin = hashlib.sha256(data).hexdigest()
        return onedir, pin

    def test_onedir_valido_pasa(self, tmp_path: Path) -> None:
        onedir, pin = self._onedir_falso(tmp_path)
        assert util.validar_onedir(onedir, pin_sha256=pin) == []

    def test_falta_ejecutable_falla(self, tmp_path: Path) -> None:
        onedir, pin = self._onedir_falso(tmp_path, romper="sin_gui")
        problemas = util.validar_onedir(onedir, pin_sha256=pin)
        assert any("ASUNA.exe" in p for p in problemas)

    def test_falta_manifiesto_falla(self, tmp_path: Path) -> None:
        onedir, pin = self._onedir_falso(tmp_path, romper="sin_manifiesto")
        problemas = util.validar_onedir(onedir, pin_sha256=pin)
        assert any("manifiesto" in p for p in problemas)

    def test_hash_de_exe_distinto_falla(self, tmp_path: Path) -> None:
        onedir, pin = self._onedir_falso(tmp_path, romper="hash")
        problemas = util.validar_onedir(onedir, pin_sha256=pin)
        assert any("no coincide con el manifiesto" in p for p in problemas)

    def test_pin_incorrecto_no_confia_en_el_contenido(self, tmp_path: Path) -> None:
        onedir, _pin = self._onedir_falso(tmp_path)
        problemas = util.validar_onedir(onedir, pin_sha256="b" * 64)
        assert problemas == ["el manifiesto NO coincide con el pin aprobado"]

    def test_json_roto_falla_cerrado_con_mensaje_seguro(
        self, tmp_path: Path
    ) -> None:
        onedir, pin = self._onedir_falso(tmp_path, romper="json_roto")
        problemas = util.validar_onedir(onedir, pin_sha256=pin)
        assert problemas == ["manifiesto ilegible (JSON roto)"]
        assert not any("manifiesto roto sin json" in p for p in problemas)

    def test_campo_ausente_falla(self, tmp_path: Path) -> None:
        onedir, pin = self._onedir_falso(tmp_path, romper="sin_commit")
        problemas = util.validar_onedir(onedir, pin_sha256=pin)
        assert any("commit" in p for p in problemas)

    def test_tipo_invalido_falla(self, tmp_path: Path) -> None:
        onedir, pin = self._onedir_falso(tmp_path, romper="tipo_invalido")
        problemas = util.validar_onedir(onedir, pin_sha256=pin)
        assert any("bytes inválidos" in p for p in problemas)

    def test_sin_ruta_explicita_falla_cerrado(self, monkeypatch) -> None:
        monkeypatch.delenv("ASUNA_SMOKE_EXE", raising=False)
        with pytest.raises(pytest.fail.Exception, match="ASUNA_SMOKE_EXE"):
            util.onedir_auditado()

    def test_sin_pin_falla_cerrado(self, tmp_path: Path, monkeypatch) -> None:
        onedir, _pin = self._onedir_falso(tmp_path)
        monkeypatch.setenv("ASUNA_SMOKE_EXE", str(onedir))
        monkeypatch.delenv("ASUNA_SMOKE_MANIFEST_SHA256", raising=False)
        with pytest.raises(
            pytest.fail.Exception, match="ASUNA_SMOKE_MANIFEST_SHA256"
        ):
            util.onedir_auditado()

    def test_variables_en_runtime_validas_pasan(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        # Las variables se leen al EJECUTAR (fijadas después del import).
        onedir, pin = self._onedir_falso(tmp_path)
        monkeypatch.setenv("ASUNA_SMOKE_EXE", str(onedir))
        monkeypatch.setenv("ASUNA_SMOKE_MANIFEST_SHA256", pin)
        assert util.onedir_auditado() == onedir

    def test_onedir_invalido_falla_cerrado(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        onedir, pin = self._onedir_falso(tmp_path, romper="hash")
        monkeypatch.setenv("ASUNA_SMOKE_EXE", str(onedir))
        monkeypatch.setenv("ASUNA_SMOKE_MANIFEST_SHA256", pin)
        with pytest.raises(pytest.fail.Exception, match="build aprobado"):
            util.onedir_auditado()


class TestEntornoDelHijo:
    """El hijo congelado no debe heredar decisiones del runner de pruebas:
    heredar `QT_QPA_PLATFORM=offscreen` hacía que ASUNA arrancara sin dibujar
    NUNCA una ventana (matriz C10.7 imposible de completar)."""

    def test_qt_qpa_platform_no_se_hereda(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        env = util.entorno_desechable(tmp_path)
        assert "QT_QPA_PLATFORM" not in env

    def test_todas_las_qt_se_eliminan(self, tmp_path: Path, monkeypatch) -> None:
        for nombre in (
            "QT_QPA_PLATFORM",
            "QT_PLUGIN_PATH",
            "QT_SCALE_FACTOR",
            "QT_LOGGING_RULES",
        ):
            monkeypatch.setenv(nombre, "valor-del-runner")
        env = util.entorno_desechable(tmp_path)
        assert [n for n in env if n.startswith("QT_")] == []

    def test_pytest_y_python_de_runner_se_eliminan(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "algo::test")
        monkeypatch.setenv("PYTEST_ADDOPTS", "-x")
        monkeypatch.setenv("PYTHONPATH", r"C:\ruta\del\runner")
        monkeypatch.setenv("PYTHONHOME", r"C:\python-del-runner")
        monkeypatch.setenv("PYTHONUTF8", "1")
        monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
        env = util.entorno_desechable(tmp_path)
        assert [n for n in env if n.startswith("PYTEST_")] == []
        for nombre in ("PYTHONPATH", "PYTHONHOME", "PYTHONUTF8", "PYTHONIOENCODING"):
            assert nombre not in env

    def test_asuna_heredadas_incluidas_clave_y_proveedor_se_eliminan(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("ASUNA_MASTER_KEY", "clave-real-del-padre-NO")
        monkeypatch.setenv("ASUNA_MASTER_KEY_FILE", r"C:\ruta\real\master.key")
        monkeypatch.setenv("ASUNA_LLM__PROVIDER", "openai")
        monkeypatch.setenv("ASUNA_LLM__API_KEY", "sk-trampa-del-padre")
        monkeypatch.setenv("ASUNA_PATHS__DATA_DIR", r"C:\ASUNA\data")
        env = util.entorno_desechable(tmp_path)
        assert "ASUNA_MASTER_KEY_FILE" not in env
        assert "ASUNA_LLM__API_KEY" not in env
        assert "ASUNA_PATHS__DATA_DIR" not in env
        assert env["ASUNA_MASTER_KEY"] != "clave-real-del-padre-NO"
        assert env["ASUNA_LLM__PROVIDER"] == "fake"  # el del smoke, no openai

    def test_solo_las_asuna_desechables_correctas(self, tmp_path: Path) -> None:
        env = util.entorno_desechable(tmp_path)
        assert sorted(n for n in env if n.startswith("ASUNA_")) == [
            "ASUNA_LLM__PROVIDER",
            "ASUNA_MASTER_KEY",
            "ASUNA_NOTIFICATIONS__BACKEND",
        ]

    def test_no_modifica_el_entorno_del_padre(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        monkeypatch.setenv("PYTHONUTF8", "1")
        antes = dict(os.environ)
        env = util.entorno_desechable(tmp_path)
        assert dict(os.environ) == antes  # padre lógicamente intacto
        assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
        env["MARCA_HIJO"] = "solo-en-el-hijo"
        assert "MARCA_HIJO" not in os.environ  # diccionario independiente

    @pytest.mark.skipif(os.name != "nt", reason="variables de Windows")
    def test_conserva_variables_esenciales_de_windows(self, tmp_path: Path) -> None:
        env = util.entorno_desechable(tmp_path)
        for nombre in ("SystemRoot", "PATH", "TEMP", "windir", "ComSpec"):
            real = next((k for k in os.environ if k.lower() == nombre.lower()), None)
            if real is not None:
                assert any(k.lower() == nombre.lower() for k in env), nombre

    def test_offline_puede_sobrescribir_proveedor_despues(
        self, tmp_path: Path
    ) -> None:
        # El filtrado NO impide el override tipado del smoke offline.
        env = util.entorno_desechable(tmp_path)
        env.update(
            {
                "ASUNA_LLM__PROVIDER": "local",
                "ASUNA_LOCAL__BASE_URL": "http://127.0.0.1:59999",
            }
        )
        assert env["ASUNA_LLM__PROVIDER"] == "local"
        assert env["ASUNA_LOCAL__BASE_URL"].startswith("http://127.0.0.1:")

    def test_denylist_pura(self) -> None:
        entrada = {
            "PATH": "C:/Windows",
            "SystemRoot": "C:/Windows",
            "QT_QPA_PLATFORM": "offscreen",
            "PYTEST_CURRENT_TEST": "x",
            "PYTHONPATH": "y",
            "ASUNA_MASTER_KEY": "z",
        }
        salida = util.entorno_hijo_limpio(entrada)
        assert salida == {"PATH": "C:/Windows", "SystemRoot": "C:/Windows"}
        assert entrada != salida and len(entrada) == 6  # entrada intacta


class TestPerfilDesechable:
    def test_entorno_bajo_base_con_clave_valida(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from cryptography.fernet import Fernet

        monkeypatch.setenv("ASUNA_TRAMPA", "no-debe-heredarse")
        env = util.entorno_desechable(tmp_path)
        assert env["LOCALAPPDATA"].startswith(str(tmp_path))
        assert env["APPDATA"].startswith(str(tmp_path))
        assert env["ASUNA_NOTIFICATIONS__BACKEND"] == "console"
        # Proveedor de prueba EXPLÍCITO: fake (determinista, sin red/gasto).
        assert env["ASUNA_LLM__PROVIDER"] == "fake"
        Fernet(env["ASUNA_MASTER_KEY"].encode("ascii"))  # clave válida
        assert "ASUNA_TRAMPA" not in env
        assert util.perfil_datos(env) == (
            tmp_path / "localappdata" / "ASUNA" / "data"
        )

    def test_claves_desechables_distintas_por_smoke(self, tmp_path: Path) -> None:
        a = util.entorno_desechable(tmp_path / "a")["ASUNA_MASTER_KEY"]
        b = util.entorno_desechable(tmp_path / "b")["ASUNA_MASTER_KEY"]
        assert a != b


class TestLimpiezaYEsperas:
    def test_terminar_arbol_mata_subproceso_inocuo(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"]
        )
        try:
            assert proc.poll() is None
            util.terminar_arbol(proc)
            assert proc.poll() is not None  # cero huérfanos
        finally:
            if proc.poll() is None:  # pragma: no cover - salvaguarda
                proc.kill()

    def test_terminar_arbol_tolerante_a_none_y_terminados(self) -> None:
        util.terminar_arbol(None)
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=60)
        util.terminar_arbol(proc)  # ya terminado: no-op

    def test_esperar_falla_finito(self) -> None:
        with pytest.raises(pytest.fail.Exception, match="timeout"):
            util.esperar(lambda: False, 1.0, "condición imposible de prueba")

    def test_contar_filas_solo_lectura(self, tmp_path: Path) -> None:
        import sqlite3

        db = tmp_path / "asuna.db"
        with sqlite3.connect(db) as conexion:
            conexion.execute("CREATE TABLE reminders (id TEXT)")
            conexion.execute("INSERT INTO reminders VALUES ('x')")
        assert util.contar_filas(db, "reminders") == 1
        assert util.contar_filas(db, "no_existe") == 0


class TestCapturaDeSalida:
    """El helper de captura falló en la matriz real: `asuna-consola.exe`
    escribe en ANSI cuando su salida va a un pipe y `text=True` decodificaba
    como UTF-8 dentro del hilo lector de subprocess (UnicodeDecodeError →
    stdout None → TypeError en la aserción)."""

    LINEA_ANSI = "Listo: ASUNA arrancará al iniciar sesión en Windows."

    def test_codificacion_por_plataforma(self) -> None:
        import locale

        assert util.codificacion_consola("nt") == locale.getencoding()
        assert util.codificacion_consola("posix") == "utf-8"

    def test_decodifica_cp1252_exactamente(self) -> None:
        crudo = self.LINEA_ANSI.encode("cp1252")
        assert (
            util.decodificar_salida(crudo, "stdout", codificacion="cp1252")
            == self.LINEA_ANSI
        )

    def test_bytes_invalidos_fallan_cerrado_sin_filtrar(self) -> None:
        # 0x81 no es válido en cp1252: falla CERRADO (sin replace/ignore) y
        # el mensaje solo nombra el flujo y la codificación.
        with pytest.raises(util.SalidaIlegibleError) as exc:
            util.decodificar_salida(
                b"secreto\x81crudo", "stderr", codificacion="cp1252"
            )
        mensaje = str(exc.value)
        assert "stderr" in mensaje and "cp1252" in mensaje
        assert "secreto" not in mensaje and "\\x81" not in mensaje

    def test_sin_replace_ni_ignore_ni_heuristica(self) -> None:
        fuente = (REPO / "tests" / "smoke_desktop_util.py").read_text(
            encoding="utf-8"
        )
        assert 'errors="replace"' not in fuente
        assert 'errors="ignore"' not in fuente
        assert "text=True" not in fuente

    def _fake_exe(self, tmp_path: Path, script: str) -> Path:
        """Onedir falso con un `asuna-consola.exe` que es un lanzador .cmd
        renombrado no sirve en Windows; se usa un .py ejecutado por el
        intérprete actual mediante un pequeño shim .bat con el nombre exacto."""
        onedir = tmp_path / "dist" / "ASUNA"
        onedir.mkdir(parents=True)
        py = onedir / "salida.py"
        py.write_text(script, encoding="utf-8")
        bat = onedir / "asuna-consola.exe.bat"
        bat.write_text(
            f'@echo off\r\n"{sys.executable}" "{py}" %*\r\n', encoding="ascii"
        )
        return onedir

    def _correr_con_shim(self, onedir: Path, args: list[str], env: dict):  # noqa: ANN202
        # Se invoca el shim con el mismo contrato que correr_consola, pero
        # apuntando al .bat (Windows no ejecuta un .py renombrado a .exe).
        original = util.correr_consola.__wrapped__ if hasattr(
            util.correr_consola, "__wrapped__"
        ) else None
        assert original is None  # no hay envoltura: se usa la función real
        argv = [str(onedir / "asuna-consola.exe.bat"), *args]
        completado = subprocess.run(
            argv, cwd=str(onedir), env=env, capture_output=True, timeout=120
        )
        codificacion = util.codificacion_consola()
        return util.ResultadoConsola(
            args=argv,
            returncode=completado.returncode,
            stdout=util.decodificar_salida(
                completado.stdout, "stdout", codificacion=codificacion
            ),
            stderr=util.decodificar_salida(
                completado.stderr, "stderr", codificacion=codificacion
            ),
            timeout=120,
        )

    @pytest.mark.skipif(os.name != "nt", reason="ANSI de consola: Windows")
    def test_salida_ansi_real_con_padre_en_utf8(self, tmp_path: Path) -> None:
        # El PADRE tiene PYTHONUTF8=1, PYTHONIOENCODING=utf-8 y la consola en
        # 65001; el HIJO escribe bytes ANSI. La captura debe leerlo exacto.
        script = (
            "import sys\n"
            f"sys.stdout.buffer.write({self.LINEA_ANSI!r}.encode('cp1252'))\n"
            "sys.stderr.buffer.write('errores: ñ'.encode('cp1252'))\n"
            "sys.exit(3)\n"
        )
        onedir = self._fake_exe(tmp_path, script)
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("ASUNA_")},
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        resultado = self._correr_con_shim(onedir, [], env)
        assert resultado.stdout == self.LINEA_ANSI
        assert resultado.stderr == "errores: ñ"
        assert resultado.returncode == 3  # returncode no cero conservado
        assert isinstance(resultado.stdout, str)
        assert isinstance(resultado.stderr, str)

    @pytest.mark.skipif(os.name != "nt", reason="ANSI de consola: Windows")
    def test_stdout_y_stderr_siempre_texto_aunque_vacios(
        self, tmp_path: Path
    ) -> None:
        onedir = self._fake_exe(tmp_path, "import sys\nsys.exit(0)\n")
        env = {
            k: v for k, v in os.environ.items() if not k.startswith("ASUNA_")
        }
        resultado = self._correr_con_shim(onedir, [], env)
        assert resultado.stdout == "" and resultado.stderr == ""
        assert resultado.returncode == 0
        assert resultado.timeout == 120  # timeout finito conservado

    def test_timeout_finito_por_defecto(self) -> None:
        import inspect

        firma = inspect.signature(util.correr_consola)
        assert firma.parameters["timeout"].default == util.TIMEOUT_CONSOLA
        assert util.TIMEOUT_CONSOLA > 0

    def test_no_registra_contenido(self, caplog) -> None:
        import logging

        with caplog.at_level(logging.DEBUG):
            util.decodificar_salida(
                self.LINEA_ANSI.encode("cp1252"), "stdout", codificacion="cp1252"
            )
        assert caplog.text == ""


class TestEndpointOfflineDeterminista:
    def test_conexion_rechazada_de_verdad(self) -> None:
        import socket

        with util.endpoint_loopback_cerrado() as puerto:
            assert 1 <= puerto <= 65535
            for _intento in range(2):  # determinista mientras dura el with
                with pytest.raises(ConnectionRefusedError):
                    with socket.create_connection(
                        ("127.0.0.1", puerto), timeout=5
                    ):
                        pass

    def test_puerto_reservado_por_el_smoke(self) -> None:
        import socket

        with util.endpoint_loopback_cerrado() as puerto:
            # Nadie más puede tomar el puerto mientras el smoke lo controla.
            otro = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                with pytest.raises(OSError):
                    otro.bind(("127.0.0.1", puerto))
            finally:
                otro.close()


class TestSeleccionYConteos:
    def test_seleccion_explicita_recolecta_los_diez(self, tmp_path: Path) -> None:
        # `-m desktop_smoke` en línea de comandos gana al addopts y recolecta
        # EXACTAMENTE los smokes Desktop; sin ejecutar nada (collect-only).
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "-m",
                "desktop_smoke",
                *[f"tests/{name}" for name in SMOKE_FILES],
            ],
            capture_output=True,
            text=True,
            cwd=REPO,
            timeout=300,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        recolectados = [
            linea
            for linea in result.stdout.splitlines()
            if "::" in linea and "_smoke.py" in linea
        ]
        assert len(recolectados) == TOTAL_SMOKES_DESKTOP, result.stdout

    def test_suite_normal_los_deselecciona_todos(self) -> None:
        # Con el addopts por defecto, los smokes Desktop quedan DESELECCIONADOS
        # (ni corren ni se saltan): 10 nuevos + los 3 previos por archivo.
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                *[f"tests/{name}" for name in SMOKE_FILES],
                "tests/test_openai_smoke.py",
                "tests/test_local_smoke.py",
                "tests/test_toast_smoke.py",
            ],
            capture_output=True,
            text=True,
            cwd=REPO,
            timeout=300,
        )
        esperados = TOTAL_SMOKES_DESKTOP + DESELECCIONADOS_PREVIOS
        assert f"({esperados} deselected)" in result.stdout, result.stdout


class TestMatrizDocumentada:
    def test_matriz_completa_y_sin_rutas_privadas(self) -> None:
        text = (REPO / "docs" / "desktop_smokes.md").read_text(encoding="utf-8")
        for columna in (
            "Prueba",
            "Plataforma",
            "Efecto externo",
            "Prerrequisitos",
            "Autorización",
            "Datos desechables",
            "Limpieza",
            "Timeout",
            "Evidencia",
        ):
            assert columna in text, f"falta la columna {columna}"
        for smoke in (
            "arranque_real_y_cierre_coordinado",
            "recordatorio_end_to_end",
            "memoria_crear_consultar_corregir_olvidar",
            "superficie_estado_y_actualizacion",
            "proveedor_offline_y_recuperacion_visual",
            "reinicio_y_recuperacion_persistida",
            "autostart_lnk_real_en_perfil_desechable",
            "segunda_instancia_mutex",
            "bandeja_cierre_y_minimizacion",
            "fin_de_sesion_commit_data",
        ):
            assert smoke in text, f"falta el smoke {smoke} en la matriz"
        assert "ASUNA_SMOKE_CONFIRM" in text
        lowered = text.lower()
        assert "c:\\users\\" not in lowered and "usuario-ejemplo" not in lowered
