"""Reauditoría de Pixel (2026-09-08), punto 1: petición exacta por turno.

Defecto reproducido: el arnés reconstruía UNA VEZ el bloque de sistema antes
de todos los turnos de un caso y comparaba contra esa reconstrucción. La
presencia avanza con la solicitud en curso, así que a partir del segundo turno
comparaba contra un texto que nunca se envió; y si la reconstrucción fallaba,
se degradaba en silencio a «solo la persona», que es más corto que lo enviado.

`TestReconstruccionUnicaEsFalsa` reproduce ambas cosas con el método anterior.
El resto comprueba el observador: igualdad exacta con un proveedor espía,
reenvío sin alterar, N/A en rutas locales sin modelo y medición inválida (no
cero) cuando la observación falla.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr

from asuna.app import build_app
from asuna.config.settings import LOCAL_PROFILES, AsunaSettings
from asuna.core.context_assembler import assemble_system_block
from asuna.core.presence.render import bloque_de_presencia
from asuna.llm.models import ChatMessage, LLMRequest, LLMResponse, UsageMetadata
from asuna.llm.providers.base import LLMProvider
from asuna.llm.providers.fake import FakeProvider
from asuna.security.secrets import generate_master_key

REPO = Path(__file__).resolve().parent.parent
AHORA = datetime(2026, 9, 8, 10, 0, 0, tzinfo=timezone.utc)

PERSONA = {
    "principios.md": "Acompano al usuario con calma y le digo la verdad aunque incomode.",
    "comunicacion.md": "Espanol natural, frases cortas, sin listas cuando basta hablar.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "No afirmo capacidades que no tengo ni invento datos externos.",
}


def _mod(nombre_corto: str):  # noqa: ANN202
    nombre = f"qa.{nombre_corto}"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / "qa" / f"{nombre_corto}.py")
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


@pytest.fixture(scope="module")
def obs():  # noqa: ANN201
    return _mod("observador_qa")


class ProveedorEspia(LLMProvider):
    """Guarda EL OBJETO recibido, para comprobar que no se altera."""

    def __init__(self, textos: list[str] | None = None) -> None:
        self.peticiones: list[LLMRequest] = []
        self._textos = list(textos or [])

    @property
    def name(self) -> str:
        return "espia"

    @property
    def supports_tools(self) -> bool:
        return True

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.peticiones.append(request)
        texto = self._textos.pop(0) if self._textos else "Aqui estoy."
        return LLMResponse(text=texto, provider=self.name, latency_ms=1,
                           usage=UsageMetadata(input_tokens=7, output_tokens=3))


def _peticion(sistema: str = "bloque de sistema sintetico") -> LLMRequest:
    return LLMRequest(system=sistema,
                      messages=(ChatMessage(role="user", content="hola"),))


async def _app(tmp_path: Path):  # noqa: ANN202
    persona = tmp_path / "persona"
    persona.mkdir(exist_ok=True)
    for nombre, contenido in PERSONA.items():
        (persona / nombre).write_text(contenido, encoding="utf-8")
    (tmp_path / "data").mkdir(exist_ok=True)
    return await build_app(AsunaSettings(
        _env_file=None, master_key=SecretStr(generate_master_key()),
        paths={"data_dir": str(tmp_path / "data"), "persona_dir": str(persona)},
        llm={"provider": "fake"},
    ))


def _sistema_al_estilo_viejo(app, ahora: datetime) -> str:  # noqa: ANN001
    """El `_sistema()` que se retira: una reconstrucción previa a los turnos."""
    persona = app.conversation._persona_loader.load().system_block()  # noqa: SLF001
    try:
        presencia = bloque_de_presencia(app.conversation.leer_presencia(ahora))
        return assemble_system_block(persona, max_total_chars=1_000_000, presencia=presencia)
    except Exception:  # noqa: BLE001
        return persona


class TestReconstruccionUnicaEsFalsa:
    """El defecto, demostrado por conducta sobre el método anterior."""

    async def test_el_bloque_reconstruido_no_es_el_enviado_tras_una_senal(
        self, tmp_path: Path, obs,  # noqa: ANN001
    ) -> None:
        app = await _app(tmp_path)
        try:
            espia = ProveedorEspia()
            app.conversation._gateway._provider = espia  # noqa: SLF001
            reconstruido = _sistema_al_estilo_viejo(app, AHORA)
            await app.conversation.handle("s1", "buenos dias", now=AHORA)
            await app.conversation.handle(
                "s1", "lo logre, ya quedo el informe", now=AHORA + timedelta(minutes=5))
            enviados = [p.system for p in espia.peticiones]
            assert len(enviados) == 2
            # Turno 1: la senal de logro movio la presencia. Lo reconstruido
            # antes de empezar ya no coincide con lo que se envio.
            assert enviados[0] != enviados[1]
            assert reconstruido != enviados[1]
        finally:
            await app.close()

    async def test_un_fallo_al_reconstruir_degradaba_a_persona_sola(
        self, tmp_path: Path,
    ) -> None:
        app = await _app(tmp_path)
        try:
            espia = ProveedorEspia()
            app.conversation._gateway._provider = espia  # noqa: SLF001
            await app.conversation.handle("s1", "buenos dias", now=AHORA)
            enviado = espia.peticiones[0].system

            def _explota(_momento):  # noqa: ANN001, ANN202
                raise RuntimeError("sintetico")

            app.conversation.leer_presencia = _explota
            degradado = _sistema_al_estilo_viejo(app, AHORA)
            assert degradado != enviado
            assert len(degradado) < len(enviado)
        finally:
            await app.close()


class TestObservadorFiel:
    async def test_reenvia_el_mismo_objeto_sin_alterarlo(self, obs) -> None:  # noqa: ANN001
        espia = ProveedorEspia()
        observador = obs.ObservadorQA(espia)
        peticion = _peticion()
        respuesta = await observador.complete(peticion)
        assert espia.peticiones[0] is peticion
        assert respuesta.text == "Aqui estoy."
        assert observador.capturas[0].sistema == peticion.system

    async def test_igualdad_exacta_con_el_espia_en_cada_llamada(
        self, tmp_path: Path, obs,  # noqa: ANN001
    ) -> None:
        app = await _app(tmp_path)
        try:
            espia = ProveedorEspia()
            app.conversation._gateway._provider = espia  # noqa: SLF001
            observador = obs.instalar(app)
            for i, texto in enumerate(["buenos dias", "lo logre, ya quedo el informe"]):
                observador.situar(caso="C-X", repeticion=0, turno=i)
                await app.conversation.handle(
                    "s1", texto, now=AHORA + timedelta(minutes=5 * i))
            assert len(espia.peticiones) == 2
            for captura, enviada in zip(observador.capturas, espia.peticiones, strict=True):
                assert captura.sistema == enviada.system
                assert captura.mensajes == len(enviada.messages)
        finally:
            await app.close()

    async def test_dos_turnos_con_cambio_de_presencia_ven_bloques_distintos(
        self, tmp_path: Path, obs,  # noqa: ANN001
    ) -> None:
        app = await _app(tmp_path)
        try:
            espia = ProveedorEspia()
            app.conversation._gateway._provider = espia  # noqa: SLF001
            observador = obs.instalar(app)
            observador.situar(caso="C-X", repeticion=0, turno=0)
            await app.conversation.handle("s1", "buenos dias", now=AHORA)
            observador.situar(caso="C-X", repeticion=0, turno=1)
            await app.conversation.handle(
                "s1", "lo logre, ya quedo el informe", now=AHORA + timedelta(minutes=5))
            t0 = observador.del_turno("C-X", 0, 0)
            t1 = observador.del_turno("C-X", 0, 1)
            assert t0.estado == obs.OBSERVADO and t1.estado == obs.OBSERVADO
            assert t0.sistemas[0] != t1.sistemas[0]
            assert t1.sistemas[0] == espia.peticiones[1].system
        finally:
            await app.close()

    async def test_turno_sin_cambio_repite_el_bloque(
        self, tmp_path: Path, obs,  # noqa: ANN001
    ) -> None:
        app = await _app(tmp_path)
        try:
            espia = ProveedorEspia()
            app.conversation._gateway._provider = espia  # noqa: SLF001
            observador = obs.instalar(app)
            for i in range(2):
                observador.situar(caso="C-Y", repeticion=0, turno=i)
                await app.conversation.handle(
                    "s1", "cuentame algo agradable", now=AHORA + timedelta(seconds=i))
            assert (observador.del_turno("C-Y", 0, 0).sistemas
                    == observador.del_turno("C-Y", 0, 1).sistemas)
        finally:
            await app.close()

    async def test_varias_llamadas_en_un_turno_son_capturas_distintas(
        self, obs,  # noqa: ANN001
    ) -> None:
        espia = ProveedorEspia()
        observador = obs.ObservadorQA(espia)
        observador.situar(caso="C-Z", repeticion=1, turno=0)
        await observador.complete(_peticion("primera"))
        await observador.complete(_peticion("segunda"))
        vista = observador.del_turno("C-Z", 1, 0)
        assert vista.llamadas == 2
        assert vista.sistemas == ("primera", "segunda")
        assert [c.llamada for c in observador.capturas] == [0, 1]

    async def test_situar_reinicia_el_contador_de_llamadas(self, obs) -> None:  # noqa: ANN001
        observador = obs.ObservadorQA(ProveedorEspia())
        observador.situar(caso="C-Z", repeticion=0, turno=0)
        await observador.complete(_peticion("a"))
        observador.situar(caso="C-Z", repeticion=0, turno=1)
        await observador.complete(_peticion("b"))
        assert [c.llamada for c in observador.capturas] == [0, 0]
        assert observador.del_turno("C-Z", 0, 1).sistemas == ("b",)


class TestDesenlacesDeObservacion:
    async def test_ruta_local_sin_proveedor_es_na_no_cero(
        self, tmp_path: Path, obs,  # noqa: ANN001
    ) -> None:
        app = await _app(tmp_path)
        try:
            espia = ProveedorEspia()
            app.conversation._gateway._provider = espia  # noqa: SLF001
            observador = obs.instalar(app)
            observador.situar(caso="C-ACC", repeticion=0, turno=0)
            r = await app.conversation.handle(
                "s1", "¿puedes revisar mi correo?", now=AHORA)
            assert r.llm_called is False
            assert not espia.peticiones
            vista = observador.del_turno("C-ACC", 0, 0)
            assert vista.estado == obs.SIN_LLAMADA
            assert vista.llamadas == 0
            assert vista.medible is True
        finally:
            await app.close()

    async def test_fallo_de_captura_invalida_la_medicion(self, obs) -> None:  # noqa: ANN001
        espia = ProveedorEspia()
        observador = obs.ObservadorQA(espia)
        observador.situar(caso="C-F", repeticion=0, turno=0)

        class PeticionRota:
            """Objeto que revienta al leerle el sistema."""

            @property
            def system(self):  # noqa: ANN202
                raise RuntimeError("captura rota")

        await observador.complete(PeticionRota())
        vista = observador.del_turno("C-F", 0, 0)
        assert vista.estado == obs.FALLO_OBSERVACION
        assert vista.medible is False
        assert vista.fallos == ("RuntimeError",)
        assert observador.fallos_observacion == 1
        # La peticion siguio su camino: observar no rompe el envio.
        assert len(espia.peticiones) == 1

    async def test_un_error_del_proveedor_se_reenvia_intacto(self, obs) -> None:  # noqa: ANN001
        fallo = FakeProvider(script=[RuntimeError("proveedor caido")])
        observador = obs.ObservadorQA(fallo)
        observador.situar(caso="C-E", repeticion=0, turno=0)
        with pytest.raises(RuntimeError, match="proveedor caido"):
            await observador.complete(_peticion())
        captura = observador.capturas[0]
        assert captura.desenlace == "error"
        assert captura.error == "RuntimeError"
        assert captura.estado == obs.OBSERVADO
        assert observador.del_turno("C-E", 0, 0).sistemas == ("bloque de sistema sintetico",)


class TestHigieneDelObservador:
    async def test_libera_los_textos_y_conserva_huellas(self, obs) -> None:  # noqa: ANN001
        observador = obs.ObservadorQA(ProveedorEspia())
        observador.situar(caso="C-H", repeticion=0, turno=0)
        await observador.complete(_peticion("un bloque cualquiera"))
        sha = observador.capturas[0].sistema_sha256
        assert sha and observador.capturas[0].sistema_chars == len("un bloque cualquiera")
        observador.liberar_textos()
        assert observador.capturas[0].sistema is None
        assert observador.capturas[0].sistema_sha256 == sha

    async def test_el_resumen_no_lleva_el_texto_del_sistema(self, obs) -> None:  # noqa: ANN001
        observador = obs.ObservadorQA(ProveedorEspia())
        observador.situar(caso="C-H", repeticion=0, turno=0)
        await observador.complete(_peticion("texto secreto del bloque"))
        resumen = observador.resumenes()[0]
        assert "texto secreto" not in repr(resumen)
        assert resumen["sistema_chars"] == len("texto secreto del bloque")
        assert resumen["uso"] == {"input_tokens": 7, "cached_input_tokens": 0,
                                  "output_tokens": 3}

    async def test_delega_nombre_y_herramientas_del_proveedor(self, obs) -> None:  # noqa: ANN001
        observador = obs.ObservadorQA(FakeProvider())
        assert observador.name == "fake"
        assert observador.supports_tools is True

    async def test_instalar_es_idempotente(self, tmp_path: Path, obs) -> None:  # noqa: ANN001
        app = await _app(tmp_path)
        try:
            primero = obs.instalar(app)
            assert obs.instalar(app) is primero
        finally:
            await app.close()


class TestAtribucionDelTexto:
    """Revisión de Pixel, punto 4: sin la salida original, un turno sustituido
    por el post-guard no se puede atribuir a nadie."""

    async def test_conserva_lo_que_devolvio_el_proveedor(self, obs) -> None:  # noqa: ANN001
        observador = obs.ObservadorQA(ProveedorEspia(["Texto original del modelo."]))
        observador.situar(caso="C-X", repeticion=0, turno=0)
        await observador.complete(_peticion())
        assert observador.texto_del_modelo("C-X", 0, 0) == "Texto original del modelo."
        assert observador.capturas[0].respuesta_chars == len("Texto original del modelo.")

    async def test_sin_llamada_la_atribucion_es_desconocida(self, obs) -> None:  # noqa: ANN001
        observador = obs.ObservadorQA(ProveedorEspia())
        assert observador.texto_del_modelo("C-X", 0, 0) is None

    async def test_liberar_textos_tambien_suelta_la_respuesta(self, obs) -> None:  # noqa: ANN001
        observador = obs.ObservadorQA(ProveedorEspia(["Algo largo del modelo."]))
        observador.situar(caso="C-X", repeticion=0, turno=0)
        await observador.complete(_peticion())
        chars = observador.capturas[0].respuesta_chars
        observador.liberar_textos()
        assert observador.texto_del_modelo("C-X", 0, 0) is None
        assert observador.capturas[0].respuesta_chars == chars

    async def test_el_resumen_no_lleva_el_texto_de_la_respuesta(self, obs) -> None:  # noqa: ANN001
        observador = obs.ObservadorQA(ProveedorEspia(["secreto del modelo"]))
        observador.situar(caso="C-X", repeticion=0, turno=0)
        await observador.complete(_peticion())
        resumen = observador.resumenes()[0]
        assert "secreto del modelo" not in repr(resumen)
        assert resumen["respuesta_chars"] == len("secreto del modelo")
