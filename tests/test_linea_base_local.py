"""CL-0: la línea base del cerebro local es reproducible, no arranca ningún
runtime, no toca el repo y su JSON no contiene contenido (solo métricas)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _modulo():  # noqa: ANN202
    nombre = "qa.linea_base_local"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / "qa" / "linea_base_local.py")
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def test_linea_base_genera_json_sin_contenido(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    lb = _modulo()
    # Jamás se consulta el puerto real durante las pruebas.
    monkeypatch.setattr(lb, "_ollama_escucha", lambda: False)
    codigo = lb.main(["--salida", str(tmp_path / "salida"), "--turnos", "8", "--llamadas", "8", "--real"])
    assert codigo == 0
    archivos = list((tmp_path / "salida").glob("linea_base_*.json"))
    assert len(archivos) == 1
    informe = json.loads(archivos[0].read_text(encoding="utf-8"))
    assert set(informe) == {"linea_base", "entorno", "nucleo_fake", "transporte_sintetico", "real_opcional"}
    nf = informe["nucleo_fake"]
    assert nf["turnos"] == 8 and len(nf["crudo_ms"]) == 8 and nf["resumen_ms"]["n"] == 3
    assert nf["contexto"]["system_chars_ultimo"] > 0 and nf["contexto"]["mensajes_n_ultimo"] >= 1
    ts = informe["transporte_sintetico"]
    assert ts["tool_call"]["ok"] and ts["incompleta_detectada"]
    assert ts["errores_por_categoria"] == {
        "json_invalido": "LLMInvalidResponseError",
        "no_objeto": "LLMInvalidResponseError",
        "sin_usage": "LLMInvalidResponseError",
        "sin_modelo": "LLMInvalidResponseError",
        "http_500": "LLMProviderError",
        "modelo_no_existe": "LLMProviderError",
        "redireccion_remota": "LLMProviderError",
        "lenta_timeout": "LLMTimeoutError",
    }
    assert ts["cancelacion_ms"] is not None and ts["cancelacion_ms"] < 1000
    # Ollama inactivo ⇒ no se arranca nada y queda la orden futura.
    assert informe["real_opcional"]["estado"] == "ollama_inactivo"
    assert "ollama serve" in informe["real_opcional"]["orden_futura"]
    # Sin contenido: ningún mensaje sintético ni texto de respuesta viaja al JSON.
    crudo = json.dumps(informe, ensure_ascii=False)
    for texto in lb.MENSAJES_SINTETICOS:
        assert texto.strip() not in crudo
    assert "Respuesta sint" not in crudo
    # Sin rutas de usuario ni identificadores personales.
    assert "usuario-ejemplo" not in crudo and "Users" not in crudo


def test_entorno_no_expone_rutas_ni_usuario() -> None:
    lb = _modulo()
    entorno = lb._entorno()
    crudo = json.dumps(entorno)
    assert set(entorno) == {"head", "sistema", "python", "gpu", "hilos_cpu"}
    assert "usuario-ejemplo" not in crudo and "\\" not in crudo and "/" not in crudo
