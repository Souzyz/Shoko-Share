"""Pruebas de la resolución de ubicaciones (config/locations.py) y de su
inyección en Settings (config/factory.py).

Cubren F-1 de la arquitectura C10: overrides SOLO desde el entorno del proceso
(anti-circularidad frente al `.env`), modo instalado absoluto, modo desarrollo
con conducta observable preservada, equivalencia de las dos vías de precedencia
y el barrido estructural (único dueño de `sys.frozen`).
"""

from __future__ import annotations

from pathlib import Path

import pytest

import asuna.config.locations as locations_module
from asuna.config.factory import build_settings
from asuna.config.locations import (
    DATA_DIR_OVERRIDE,
    ENV_FILE_OVERRIDE,
    PERSONA_DIR_OVERRIDE,
    AsunaLocations,
    LocationMode,
    LocationsError,
    resolve_locations,
)
from asuna.config.settings import AsunaSettings


def _resolve(
    *,
    environ: dict[str, str] | None = None,
    frozen: bool = False,
    executable_dir: Path = Path("/opt/asuna/bin"),
    cwd: Path = Path("/work"),
) -> AsunaLocations:
    return resolve_locations(
        environ=environ or {},
        frozen=frozen,
        executable_dir=executable_dir,
        cwd=cwd,
    )


class TestDevelopmentDefaults:
    def test_dev_defaults_match_historical_behavior(self) -> None:
        loc = _resolve(frozen=False)
        assert loc.mode is LocationMode.DEVELOPMENT
        # Idénticos a los defaults históricos (PathsSettings + env_file=".env").
        assert loc.env_file == Path(".env")
        assert loc.data_dir == Path("data")
        assert loc.persona_dir == Path("persona")

    def test_dev_relative_override_stays_relative(self) -> None:
        # Conducta observable actual: un override en desarrollo se usa TAL CUAL,
        # sin forzar absolutos (como haría pydantic hoy).
        loc = _resolve(
            frozen=False,
            environ={DATA_DIR_OVERRIDE: "otra/carpeta"},
        )
        assert loc.data_dir == Path("otra/carpeta")
        assert not loc.data_dir.is_absolute()


class TestInstalledMode:
    def test_installed_defaults_are_absolute_under_localappdata(
        self, tmp_path: Path
    ) -> None:
        loc = _resolve(frozen=True, environ={"LOCALAPPDATA": str(tmp_path)})
        base = tmp_path / "ASUNA"
        assert loc.mode is LocationMode.INSTALLED
        assert loc.data_dir == base / "data"
        assert loc.persona_dir == base / "persona"
        assert loc.env_file == base / ".env"
        for path in (loc.data_dir, loc.persona_dir, loc.env_file):
            assert path.is_absolute()

    def test_installed_without_localappdata_raises_typed_error(self) -> None:
        # Fail-closed: sin LOCALAPPDATA no hay raíz de datos válida y NO se cae a
        # la carpeta del ejecutable. Error tipado y seguro, sin rutas creadas.
        with pytest.raises(LocationsError):
            _resolve(frozen=True, environ={})
        with pytest.raises(LocationsError):
            _resolve(frozen=True, environ={"LOCALAPPDATA": "   "})

    def test_installed_relative_override_is_normalized_lexically(
        self, tmp_path: Path
    ) -> None:
        cwd = tmp_path / "trabajo"
        loc = _resolve(
            frozen=True,
            environ={"LOCALAPPDATA": str(tmp_path), DATA_DIR_OVERRIDE: "a/../b/./c"},
            cwd=cwd,
        )
        # `.` y `..` colapsados léxicamente contra el cwd, sin tocar el disco.
        assert loc.data_dir == cwd / "b" / "c"
        assert ".." not in loc.data_dir.parts

    def test_installed_relative_override_is_absolute_against_cwd(
        self, tmp_path: Path
    ) -> None:
        cwd1 = tmp_path / "work1"
        cwd2 = tmp_path / "work2"
        env = {"LOCALAPPDATA": str(tmp_path), DATA_DIR_OVERRIDE: "rel/sub"}
        loc1 = _resolve(frozen=True, environ=env, cwd=cwd1)
        loc2 = _resolve(frozen=True, environ=env, cwd=cwd2)
        # Absoluto y determinista: cada cwd produce SU propia ruta absoluta.
        assert loc1.data_dir == cwd1 / "rel" / "sub"
        assert loc2.data_dir == cwd2 / "rel" / "sub"
        assert loc1.data_dir.is_absolute() and loc2.data_dir.is_absolute()
        assert loc1.data_dir != loc2.data_dir

    def test_installed_absolute_override_used_verbatim(self, tmp_path: Path) -> None:
        target = tmp_path / "datos_fijos"
        loc = _resolve(
            frozen=True,
            environ={"LOCALAPPDATA": str(tmp_path), PERSONA_DIR_OVERRIDE: str(target)},
        )
        assert loc.persona_dir == target
        assert loc.persona_dir.is_absolute()


class TestPurity:
    def test_resolve_reads_nothing_outside_parameters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Aunque el entorno REAL tenga overrides y sys diga "frozen", la función
        # pura solo mira sus parámetros: environ vacío ⇒ defaults de desarrollo.
        monkeypatch.setenv(DATA_DIR_OVERRIDE, "no/debe/verse")
        monkeypatch.setattr("sys.frozen", True, raising=False)
        loc = _resolve(frozen=False, environ={})
        assert loc.data_dir == Path("data")


class TestInjectionIntoSettings:
    def test_build_settings_injects_installed_absolute_paths(
        self, tmp_path: Path
    ) -> None:
        loc = _resolve(frozen=True, environ={"LOCALAPPDATA": str(tmp_path)})
        settings = build_settings(locations=loc)
        base = tmp_path / "ASUNA"
        assert settings.paths.data_dir == base / "data"
        assert settings.paths.persona_dir == base / "persona"
        # Rutas derivadas también absolutas (db y logs cuelgan de data_dir).
        assert settings.paths.db_file == base / "data" / "asuna.db"
        assert settings.paths.log_dir == base / "data" / "logs"

    def test_build_settings_dev_matches_historical_paths(self) -> None:
        loc = _resolve(frozen=False, environ={})
        settings = build_settings(locations=loc)
        # Igualdad con la conducta observable actual.
        assert settings.paths.data_dir == Path("data")
        assert settings.paths.persona_dir == Path("persona")


class TestAntiCircularity:
    def test_path_override_in_dotenv_is_ignored_for_locations(
        self, tmp_path: Path
    ) -> None:
        # El override de ubicación puesto SOLO en el `.env` NO debe decidir dónde
        # están las rutas: leerlo del `.env` sería circular. resolve_locations
        # mira el entorno (vacío) ⇒ default; la inyección gana sobre el dotenv.
        env_file = tmp_path / ".env"
        env_file.write_text(
            f"{DATA_DIR_OVERRIDE}={tmp_path / 'desde_dotenv'}\n", encoding="utf-8"
        )
        loc = AsunaLocations(
            mode=LocationMode.DEVELOPMENT,
            env_file=env_file,
            data_dir=Path("data"),
            persona_dir=Path("persona"),
        )
        settings = build_settings(locations=loc)
        # El valor del `.env` se ignora para localizar rutas.
        assert settings.paths.data_dir == Path("data")
        assert settings.paths.data_dir != tmp_path / "desde_dotenv"

    def test_non_location_dotenv_values_still_apply(self, tmp_path: Path) -> None:
        # Anti-circularidad NO significa ignorar el `.env`: variables que no son
        # ubicación (p. ej. proveedor) siguen leyéndose de él con normalidad.
        env_file = tmp_path / ".env"
        env_file.write_text("ASUNA_LLM__PROVIDER=openai\n", encoding="utf-8")
        loc = AsunaLocations(
            mode=LocationMode.DEVELOPMENT,
            env_file=env_file,
            data_dir=Path("data"),
            persona_dir=Path("persona"),
        )
        settings = build_settings(locations=loc)
        assert settings.llm.provider == "openai"


class TestPrecedenceEquivalence:
    def test_injection_does_not_clobber_env_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Un override de ruta en el ENTORNO real se aplica igual por las dos
        # vías: pydantic directo y locations→inyección coinciden (la inyección
        # deriva del MISMO entorno, así que no pisa nada distinto).
        target = tmp_path / "datos_env"
        monkeypatch.setenv(DATA_DIR_OVERRIDE, str(target))
        directo = AsunaSettings(_env_file=None).paths.data_dir  # type: ignore[call-arg]
        loc = _resolve(frozen=False, environ={DATA_DIR_OVERRIDE: str(target)})
        via_factory = build_settings(locations=loc).paths.data_dir
        assert directo == target
        assert via_factory == target
        assert directo == via_factory


class TestStructuralSweep:
    def test_sys_frozen_lives_only_in_locations(self) -> None:
        # Barrido: `sys.frozen` es un detalle de plataforma que SOLO locations.py
        # debe conocer. Cualquier otro módulo que lo consulte es una fuga del
        # contrato de ubicaciones.
        import asuna

        src_root = Path(asuna.__file__).resolve().parent
        needles = ('sys, "frozen"', "sys.frozen", "getattr(sys")
        offenders: list[str] = []
        for path in src_root.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if any(needle in text for needle in needles):
                offenders.append(path.name)
        assert offenders == ["locations.py"], offenders

    def test_current_locations_is_the_only_impure_entry(self) -> None:
        # La envoltura impura existe y devuelve ubicaciones coherentes con el
        # proceso real (en la suite: desarrollo, no congelado).
        loc = locations_module.current_locations()
        assert loc.mode is LocationMode.DEVELOPMENT
        assert loc.data_dir == Path("data")


class TestHelpHasNoEffect:
    def test_help_never_builds_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `--help` sale por argparse ANTES de construir Settings/ubicaciones.
        import asuna.interfaces.cli.main as cli_main

        def _boom(*_a: object, **_k: object) -> AsunaSettings:
            raise AssertionError("build_settings no debe llamarse con --help")

        monkeypatch.setattr(cli_main, "build_settings", _boom)
        with pytest.raises(SystemExit) as exc:
            cli_main.main(["--help"])
        assert exc.value.code == 0
