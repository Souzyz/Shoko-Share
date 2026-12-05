"""C11.6-A — configuración de presencia y copy tipado.

Contrato vinculante: v1.2 Anexo B + addendum §1 (DR1: enabled=True), §6
(matriz cerrada por TurnTone; «intensidad ≥ 2» RETIRADA) y §7 (textos
exactos: «conque» junto; «Listo. Seguimos con calma.»).
"""

from __future__ import annotations

import enum
import itertools
import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from asuna.config import settings as settings_module
from asuna.config.settings import DEFAULTS_FILE, AsunaSettings, PresenceSettings
from asuna.config.simple_yaml import load_simple_yaml
from asuna.core.presence import (
    COPY_POR_CLAVE,
    MODOS_POR_TONO,
    SIN_COPY,
    TONOS_AFECTIVOS,
    TONOS_NO_AFECTIVOS,
    PresenceCopyKey,
    PresenceMode,
    TurnTone,
    canonicalizar,
    componer_con_copy,
    copy_de,
    copy_key_de,
    copy_para_turno,
    copy_reinicio_ok,
)

REPO = Path(__file__).resolve().parent.parent
FUENTE_COPY = REPO / "src" / "asuna" / "core" / "presence" / "copy.py"

# Textos exactos vinculantes (declarados aquí, independientes del módulo).
TEXTOS = {
    PresenceCopyKey.CALMA: "",
    PresenceCopyKey.ALEGRIA_SUAVE: "Me alegra.",
    PresenceCopyKey.ENTUSIASMO: "Esto me emociona, el usuario.",
    PresenceCopyKey.TERNURA: "Vamos con calma.",
    PresenceCopyKey.PREOCUPACION: "Me preocupa un poco.",
    PresenceCopyKey.CONCENTRACION: "Sigo el hilo.",
    PresenceCopyKey.JUEGO: "Ah, conque esas tenemos.",
    PresenceCopyKey.RECUPERACION: "Bajemos el ritmo un momento.",
    PresenceCopyKey.REINICIO_OK: "Listo. Seguimos con calma.",
}

# Matriz cerrada del addendum §6 (declarada aquí, independiente del módulo).
MATRIZ = {
    TurnTone.CELEBRA: {PresenceMode.ALEGRIA_SUAVE, PresenceMode.ENTUSIASMO},
    TurnTone.ACOMPANA: {
        PresenceMode.TERNURA,
        PresenceMode.PREOCUPACION_SERENA,
        PresenceMode.RECUPERACION,
    },
    TurnTone.ENFOCA: {PresenceMode.CONCENTRACION},
    TurnTone.JUGUETEA: {PresenceMode.JUEGO},
    TurnTone.INFORMA: set(),
    TurnTone.CONFIRMA: set(),
    TurnTone.ERROR: set(),
    TurnTone.RECHAZA: set(),
    TurnTone.GUARDA: set(),
    TurnTone.CIERRE: set(),
}

NO_CALMA = tuple(m for m in PresenceMode if m is not PresenceMode.CALMA)
CANONICOS = [(PresenceMode.CALMA, 0)] + [
    (m, i) for m in NO_CALMA for i in (1, 2, 3)
]
NO_CANONICOS = [(PresenceMode.CALMA, i) for i in (1, 2, 3)] + [
    (m, 0) for m in NO_CALMA
]


def settings(**kwargs):  # noqa: ANN003, ANN201
    """Settings sin leer un `.env` real del directorio de trabajo."""
    kwargs.setdefault("_env_file", None)
    return AsunaSettings(**kwargs)  # type: ignore[arg-type]


# --- Tabla de copy ------------------------------------------------------------


class TestTablaDeCopy:
    def test_exhaustiva_y_textos_exactos(self) -> None:
        assert set(COPY_POR_CLAVE) == set(PresenceCopyKey)
        assert dict(COPY_POR_CLAVE) == TEXTOS
        for clave in PresenceCopyKey:
            assert copy_de(clave) == TEXTOS[clave]
        assert len(TEXTOS) == 9

    def test_espacios_y_puntuacion(self) -> None:
        for clave, texto in TEXTOS.items():
            if clave is PresenceCopyKey.CALMA:
                continue
            assert texto == texto.strip()
            assert "  " not in texto
            assert texto.endswith(".")
            assert texto[0].isupper()
        assert "conque" in TEXTOS[PresenceCopyKey.JUEGO]
        assert "con que" not in TEXTOS[PresenceCopyKey.JUEGO]
        assert TEXTOS[PresenceCopyKey.REINICIO_OK] == "Listo. Seguimos con calma."
        assert "Empezamos" not in TEXTOS[PresenceCopyKey.REINICIO_OK]

    def test_tablas_inmutables(self) -> None:
        with pytest.raises(TypeError):
            COPY_POR_CLAVE[PresenceCopyKey.CALMA] = "hola"  # type: ignore[index]
        with pytest.raises(TypeError):
            MODOS_POR_TONO[TurnTone.INFORMA] = frozenset({PresenceMode.JUEGO})  # type: ignore[index]
        with pytest.raises(AttributeError):
            MODOS_POR_TONO[TurnTone.CELEBRA].add(PresenceMode.JUEGO)  # type: ignore[attr-defined]
        for coleccion in (TONOS_AFECTIVOS, TONOS_NO_AFECTIVOS):
            assert isinstance(coleccion, frozenset)

    def test_calma_siempre_vacia(self) -> None:
        assert copy_de(PresenceCopyKey.CALMA) == SIN_COPY == ""
        for tono in TurnTone:
            assert copy_para_turno(PresenceMode.CALMA, 0, tono) == SIN_COPY

    def test_reinicio_ok_separado_y_no_derivable(self) -> None:
        assert copy_reinicio_ok() == "Listo. Seguimos con calma."
        for (modo, intensidad), tono in itertools.product(CANONICOS, TurnTone):
            assert copy_para_turno(modo, intensidad, tono) != copy_reinicio_ok()
        # Ningún modo deriva la clave REINICIO_OK.
        assert PresenceCopyKey.REINICIO_OK not in {copy_key_de(m) for m in PresenceMode}

    def test_tipos_equivocados_no_se_coaccionan(self) -> None:
        with pytest.raises(TypeError):
            copy_de("juego")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            copy_de(PresenceMode.JUEGO)  # type: ignore[arg-type]
        invalidos = (
            ("juego", 2, TurnTone.JUGUETEA),
            (PresenceMode.JUEGO, "2", TurnTone.JUGUETEA),
            (PresenceMode.JUEGO, True, TurnTone.JUGUETEA),
            (PresenceMode.JUEGO, 2.0, TurnTone.JUGUETEA),
            (PresenceMode.JUEGO, 2, "juguetea"),
            (PresenceMode.JUEGO, 2, PresenceCopyKey.JUEGO),
            (None, 2, TurnTone.JUGUETEA),
        )
        for modo, intensidad, tono in invalidos:
            with pytest.raises(TypeError):
                copy_para_turno(modo, intensidad, tono)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            componer_con_copy(None, "cuerpo")  # type: ignore[arg-type]


# --- Matriz cerrada 22 × 10 ------------------------------------------------------


class TestMatrizCerrada:
    def test_matriz_del_modulo_es_la_del_addendum(self) -> None:
        assert set(MODOS_POR_TONO) == set(TurnTone)
        assert {t: set(m) for t, m in MODOS_POR_TONO.items()} == MATRIZ
        assert TONOS_AFECTIVOS == {
            TurnTone.CELEBRA, TurnTone.ACOMPANA, TurnTone.ENFOCA, TurnTone.JUGUETEA
        }
        assert TONOS_NO_AFECTIVOS == set(TurnTone) - TONOS_AFECTIVOS
        assert len(TONOS_NO_AFECTIVOS) == 6

    def test_22_estados_por_10_tonos(self) -> None:
        autorizados = rechazados = 0
        for (modo, intensidad), tono in itertools.product(CANONICOS, TurnTone):
            resultado = copy_para_turno(modo, intensidad, tono)
            if modo is not PresenceMode.CALMA and modo in MATRIZ[tono]:
                assert resultado == TEXTOS[copy_key_de(modo)], (modo, intensidad, tono)
                autorizados += 1
            else:
                assert resultado == SIN_COPY, (modo, intensidad, tono)
                rechazados += 1
        assert autorizados == 21 and rechazados == 199
        assert autorizados + rechazados == 22 * 10

    def test_intensidad_1_tambien_autoriza_regla_antigua_retirada(self) -> None:
        assert copy_para_turno(PresenceMode.ENTUSIASMO, 1, TurnTone.CELEBRA) == (
            "Esto me emociona, el usuario."
        )
        assert copy_para_turno(PresenceMode.TERNURA, 1, TurnTone.ACOMPANA) == (
            "Vamos con calma."
        )
        fuente = FUENTE_COPY.read_text(encoding="utf-8")
        for resto in (">= 2", ">=2", "intensidad >= ", "intensidad < 2"):
            assert resto not in fuente, resto

    def test_no_canonicos_sin_copy(self) -> None:
        for modo, intensidad in NO_CANONICOS:
            assert canonicalizar(modo, intensidad) == (PresenceMode.CALMA, 0)
            for tono in TurnTone:
                assert copy_para_turno(modo, intensidad, tono) == SIN_COPY
        for tono in TurnTone:
            assert copy_para_turno(PresenceMode.JUEGO, 4, tono) == SIN_COPY
            assert copy_para_turno(PresenceMode.JUEGO, -1, tono) == SIN_COPY

    def test_tonos_no_afectivos_nunca_autorizan(self) -> None:
        for tono in TONOS_NO_AFECTIVOS:
            for modo, intensidad in CANONICOS:
                assert copy_para_turno(modo, intensidad, tono) == SIN_COPY


# --- Composición ------------------------------------------------------------------


class TestComposicion:
    def test_un_solo_espacio_y_antes_del_cuerpo(self) -> None:
        assert componer_con_copy("Me alegra.", "Quedó guardado.") == "Me alegra. Quedó guardado."
        assert componer_con_copy(SIN_COPY, "Quedó guardado.") == "Quedó guardado."
        assert componer_con_copy("Me alegra.", "") == "Me alegra."
        assert componer_con_copy("Me alegra.", "   ") == "Me alegra."

    def test_nunca_dos_prefijos(self) -> None:
        una_vez = componer_con_copy("Me alegra.", "Quedó guardado.")
        assert componer_con_copy("Me alegra.", una_vez) == una_vez
        assert componer_con_copy("Me alegra.", "Me alegra.") == "Me alegra."
        assert una_vez.count("Me alegra.") == 1

    def test_solo_copy_aprobado(self) -> None:
        with pytest.raises(ValueError):
            componer_con_copy("Te necesito.", "cuerpo")
        with pytest.raises(ValueError):
            componer_con_copy("Me alegra", "cuerpo")  # sin punto: no es la tabla
        with pytest.raises(ValueError):
            componer_con_copy(" Me alegra.", "cuerpo")


# --- Pureza y privacidad ------------------------------------------------------------


class TestPureza:
    def test_cero_importaciones_prohibidas(self) -> None:
        fuente = FUENTE_COPY.read_text(encoding="utf-8")
        for prohibido in (
            "PySide6", "qasync", "asuna.storage", "asuna.llm", "asuna.persona",
            "asuna.interfaces", "import logging", "getLogger", "datetime",
            "os.environ", "getenv", "open(", "re.compile", "import re",
        ):
            assert prohibido not in fuente, prohibido
        codigo = (
            "import sys, json\n"
            "import asuna.core.presence.copy\n"
            "print(json.dumps(sorted(m for m in sys.modules if any(p in m for p in ("
            "'PySide6', 'qasync', 'asuna.interfaces', 'asuna.storage', 'asuna.llm',"
            " 'asuna.persona', 'asuna.config', 'logging')))))\n"
        )
        proceso = subprocess.run(
            [sys.executable, "-c", codigo], capture_output=True, text=True,
            cwd=REPO, timeout=60,
        )
        assert proceso.returncode == 0, proceso.stderr
        assert json.loads(proceso.stdout.strip()) == []

    def test_sin_logs_ni_estado_mutable(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG):
            for (modo, intensidad), tono in itertools.product(CANONICOS, TurnTone):
                copy_para_turno(modo, intensidad, tono)
            copy_reinicio_ok()
            componer_con_copy("Me alegra.", "x")
        assert caplog.records == []
        import asuna.core.presence.copy as modulo

        mutables = [
            n for n, v in vars(modulo).items()
            if not n.startswith("__") and isinstance(v, (dict, list, set))
        ]
        assert mutables == []

    def test_las_frases_no_aparecen_en_repr_de_estado_ni_dto(self) -> None:
        from datetime import datetime, timezone

        from asuna.core.presence import PresenceOrigin, PresenceState
        from asuna.interfaces.presentation.dtos import dto_de_presencia

        t = datetime(2026, 8, 1, tzinfo=timezone.utc)
        for modo, intensidad in CANONICOS:
            estado = PresenceState(
                modo=modo, intensidad=intensidad, desde=t, ultimo_impulso=t,
                ultima_actividad=t, origen=PresenceOrigin.SENAL_DE_MAX,
            )
            volcado = f"{estado!r} {dto_de_presencia(estado)!r} {json.dumps(dto_de_presencia(estado).model_dump(mode='json'))}"
            for texto in TEXTOS.values():
                if texto:
                    assert texto not in volcado


# --- PresenceSettings ------------------------------------------------------------------


class TestPresenceSettings:
    def test_modelo_estricto_y_default_true(self) -> None:
        assert PresenceSettings().enabled is True
        assert PresenceSettings(enabled=False).enabled is False
        with pytest.raises(ValidationError):
            PresenceSettings(enable=True)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            PresenceSettings(enabled="palomas")  # type: ignore[arg-type]
        assert issubclass(PresenceSettings, settings_module._StrictModel)
        assert set(PresenceSettings.model_fields) == {"enabled"}

    def test_defaults_yaml_declara_enabled_true(self) -> None:
        datos = load_simple_yaml(DEFAULTS_FILE)
        assert datos["presence"] == {"enabled": True}
        assert settings().presence.enabled is True
        assert isinstance(settings().presence, PresenceSettings)

    def test_override_por_entorno(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ASUNA_PRESENCE__ENABLED", "false")
        assert settings().presence.enabled is False
        monkeypatch.setenv("ASUNA_PRESENCE__ENABLED", "true")
        assert settings().presence.enabled is True
        monkeypatch.setenv("ASUNA_PRESENCE__ENABLED", "0")
        assert settings().presence.enabled is False
        monkeypatch.setenv("ASUNA_PRESENCE__ENABLED", "palomas")
        with pytest.raises(ValidationError):
            settings()

    def test_clave_desconocida_en_entorno_y_yaml(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_PRESENCE__ENABLE", "false")
        with pytest.raises(ValidationError, match="enable"):
            settings()
        monkeypatch.delenv("ASUNA_PRESENCE__ENABLE")
        custom = tmp_path / "defaults.yaml"
        custom.write_text("presence:\n  enable: true\n", encoding="utf-8")
        monkeypatch.setattr(settings_module, "DEFAULTS_FILE", custom)
        with pytest.raises(ValidationError, match="enable"):
            settings()

    def test_dotenv_y_precedencia(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("ASUNA_PRESENCE__ENABLED=false\n", encoding="utf-8")
        assert AsunaSettings(_env_file=env_file).presence.enabled is False  # type: ignore[call-arg]
        # entorno > .env
        monkeypatch.setenv("ASUNA_PRESENCE__ENABLED", "true")
        assert AsunaSettings(_env_file=env_file).presence.enabled is True  # type: ignore[call-arg]
        # construcción directa > entorno
        assert AsunaSettings(  # type: ignore[call-arg]
            _env_file=env_file, presence=PresenceSettings(enabled=False)
        ).presence.enabled is False
        # yaml propio > default del modelo, y entorno > yaml
        monkeypatch.delenv("ASUNA_PRESENCE__ENABLED")
        custom = tmp_path / "defaults.yaml"
        custom.write_text("presence:\n  enabled: false\n", encoding="utf-8")
        monkeypatch.setattr(settings_module, "DEFAULTS_FILE", custom)
        assert settings().presence.enabled is False
        monkeypatch.setenv("ASUNA_PRESENCE__ENABLED", "true")
        assert settings().presence.enabled is True

    def test_ninguna_lectura_directa_de_entorno_fuera_de_settings(self) -> None:
        raiz = REPO / "src" / "asuna"
        for ruta in (
            raiz / "core" / "conversation.py",
            *sorted((raiz / "core" / "presence").glob("*.py")),
        ):
            fuente = ruta.read_text(encoding="utf-8")
            assert "os.environ" not in fuente and "getenv" not in fuente, ruta.name
            assert "ASUNA_PRESENCE" not in fuente, ruta.name

    def test_la_api_exige_enums_aunque_sean_de_str(self) -> None:
        # Un enum de str es igual a su cadena por diseño de Python; por eso
        # la API tipada (no la tabla) es la frontera: rechaza strings.
        assert isinstance(PresenceCopyKey.JUEGO, enum.Enum)
        with pytest.raises(TypeError):
            copy_de("juego")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            copy_para_turno("juego", 2, "juguetea")  # type: ignore[arg-type]
