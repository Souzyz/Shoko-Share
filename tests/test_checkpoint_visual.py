"""Pipeline del checkpoint visual (D6): manifiesto y verificación.

El render completo (52 escenas × 3 resoluciones) se ejecuta fuera de la suite;
aquí se prueba la maquinaria con un subconjunto y las verificaciones con casos
adversariales (captura ajena, dimensiones cambiadas, imagen plana).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

_RUTA = Path(__file__).resolve().parent.parent / "qa" / "checkpoint_visual.py"
_spec = importlib.util.spec_from_file_location("qa_checkpoint_visual", _RUTA)
cv = importlib.util.module_from_spec(_spec)
sys.modules["qa_checkpoint_visual"] = cv
_spec.loader.exec_module(cv)


class TestProposito:
    def test_cada_escena_declara_estado_y_decision(self) -> None:
        from asuna.interfaces.desktop.screenshots import SCENES

        assert set(cv.PROPOSITO) == set(SCENES)
        for escena, (estado, decision) in cv.PROPOSITO.items():
            assert estado, escena
            assert decision, escena

    def test_sin_datos_reales_en_el_manifiesto(self) -> None:
        # El propósito es texto fijo del repositorio: ni nombres ni horarios
        # personales del usuario.
        blob = " ".join(
            f"{estado} {decision}"
            for estado, decision in cv.PROPOSITO.values()
        )
        assert "el usuario" not in blob


class TestPngUtml:
    def test_dimensiones_reales(self, qtbot, tmp_path: Path) -> None:
        from asuna.interfaces.desktop.screenshots import render_all

        render_all(tmp_path, scenes=("gate",))
        for nombre, (w, h) in (
            ("gate__1920x1080.png", (1920, 1080)),
            ("gate__1366x768.png", (1366, 768)),
            ("gate__900x600.png", (900, 600)),
        ):
            assert cv._png_dimensiones(tmp_path / nombre) == (w, h)

    def test_deteccion_de_imagen_plana(self, qtbot, tmp_path: Path) -> None:
        from PySide6.QtGui import QColor, QImage

        plana = QImage(64, 64, QImage.Format.Format_RGB32)
        plana.fill(QColor("#17141A"))
        plana.save(str(tmp_path / "plana.png"))
        assert cv._png_es_plano(tmp_path / "plana.png") is True

        from asuna.interfaces.desktop.screenshots import render_all

        render_all(tmp_path, scenes=("gate",))
        assert cv._png_es_plano(tmp_path / "gate__900x600.png") is False


class TestVerificacion:
    def _mini_checkpoint(self, tmp_path: Path, monkeypatch) -> Path:  # noqa: ANN001
        # Reduce el catálogo a dos escenas para probar la maquinaria.
        import asuna.interfaces.desktop.screenshots as s

        monkeypatch.setattr(s, "SCENES", ("gate", "hoy_vacio"))
        destino = tmp_path / "cp"
        cv.generar(destino)
        return destino

    def test_generar_produce_manifiesto_completo(
        self, qtbot, tmp_path: Path, monkeypatch
    ) -> None:
        destino = self._mini_checkpoint(tmp_path, monkeypatch)
        manifiesto = json.loads(
            (destino / "manifiesto.json").read_text(encoding="utf-8")
        )
        assert manifiesto["capturas"] == 6
        for entrada in manifiesto["entradas"]:
            for campo in (
                "archivo", "escena", "resolucion", "ancho", "alto",
                "bytes", "sha256", "estado", "decision_visual",
            ):
                assert entrada[campo], campo
            assert len(entrada["sha256"]) == 64

    def test_verificar_en_limpio(self, qtbot, tmp_path: Path, monkeypatch) -> None:
        destino = self._mini_checkpoint(tmp_path, monkeypatch)
        assert cv.verificar(destino) == []

    def test_detecta_captura_ajena(self, qtbot, tmp_path: Path, monkeypatch) -> None:
        destino = self._mini_checkpoint(tmp_path, monkeypatch)
        (destino / "intrusa__900x600.png").write_bytes(
            (destino / "gate__900x600.png").read_bytes()
        )
        problemas = cv.verificar(destino)
        assert any("AJENA intrusa" in p for p in problemas)

    def test_detecta_captura_faltante(self, qtbot, tmp_path: Path, monkeypatch) -> None:
        destino = self._mini_checkpoint(tmp_path, monkeypatch)
        (destino / "gate__1366x768.png").unlink()
        problemas = cv.verificar(destino)
        assert any("FALTA gate__1366x768.png" in p for p in problemas)

    def test_detecta_manipulacion(self, qtbot, tmp_path: Path, monkeypatch) -> None:
        destino = self._mini_checkpoint(tmp_path, monkeypatch)
        ruta = destino / "hoy_vacio__900x600.png"
        datos = bytearray(ruta.read_bytes())
        datos[-20] ^= 0xFF
        ruta.write_bytes(bytes(datos))
        problemas = cv.verificar(destino)
        assert any("SHA hoy_vacio__900x600.png" in p for p in problemas)
