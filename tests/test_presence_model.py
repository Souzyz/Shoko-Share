"""C11.1 — modelo puro de presencia (contrato v1.2 + addendum).

Cubre: espacio canónico de 22 estados, tablas de derivación, umbrales
actuales (600/6/1800/7200 s), señales y permanencia, relojes hostiles,
mil señales alternadas, determinismo/idempotencia, repr seguro y pureza
del paquete (cero Qt/storage/providers/Persona/interfaces).
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from asuna.core.presence import (
    DECAIMIENTO_S,
    INACTIVIDAD_MAX_S,
    PERMANENCIA_MIN_S,
    PREOCUPACION_MAX_S,
    SENAL_A_MODO,
    Expresion,
    PresenceCopyKey,
    PresenceMode,
    PresenceOrigin,
    PresenceSignal,
    PresenceState,
    Prosodia,
    TurnTone,
    aplicar_senal,
    avance_presencia,
    canonicalizar,
    copy_key_de,
    energia_de,
    estado_inicial,
    expresion_de,
    modo_objetivo_de,
    prosodia_de,
    valencia_de,
)

REPO = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 3, 14, 12, 0, 0, tzinfo=timezone.utc)

MODOS = tuple(PresenceMode)
NO_CALMA = tuple(m for m in MODOS if m is not PresenceMode.CALMA)
CANONICOS = {(PresenceMode.CALMA, 0)} | {
    (m, i) for m in NO_CALMA for i in (1, 2, 3)
}


def s(segundos: float) -> timedelta:
    return timedelta(seconds=segundos)


def estado(
    modo: PresenceMode,
    intensidad: int,
    *,
    desde: datetime = T0,
    impulso: datetime | None = None,
    actividad: datetime | None = None,
    origen: PresenceOrigin = PresenceOrigin.SENAL_DE_MAX,
) -> PresenceState:
    return PresenceState(
        modo=modo,
        intensidad=intensidad,
        desde=desde,
        ultimo_impulso=impulso if impulso is not None else desde,
        ultima_actividad=actividad if actividad is not None else desde,
        origen=origen,
    )


class TestEspacioCanonico:
    def test_las_32_combinaciones_brutas_dan_22_fijos_y_10_colapsos(self) -> None:
        fijos = 0
        colapsados = 0
        for modo in MODOS:
            for intensidad in (0, 1, 2, 3):
                resultado = canonicalizar(modo, intensidad)
                assert resultado in CANONICOS
                if resultado == (modo, intensidad):
                    fijos += 1
                else:
                    colapsados += 1
                    assert resultado == (PresenceMode.CALMA, 0)
        assert fijos == 22
        assert colapsados == 10
        assert len(CANONICOS) == 22

    def test_calma_solo_existe_en_cero(self) -> None:
        for intensidad in (1, 2, 3):
            assert canonicalizar(PresenceMode.CALMA, intensidad) == (
                PresenceMode.CALMA,
                0,
            )

    def test_no_calma_con_cero_es_calma(self) -> None:
        for modo in NO_CALMA:
            assert canonicalizar(modo, 0) == (PresenceMode.CALMA, 0)

    def test_intensidades_fuera_de_rango_se_saturan(self) -> None:
        assert canonicalizar(PresenceMode.JUEGO, 7) == (PresenceMode.JUEGO, 3)
        assert canonicalizar(PresenceMode.JUEGO, -2) == (PresenceMode.CALMA, 0)
        assert canonicalizar(PresenceMode.CALMA, 9) == (PresenceMode.CALMA, 0)


class TestTablasDerivadas:
    ESPERADO = {
        PresenceMode.CALMA: (0, 1, Expresion.NEUTRAL_SERENA, Prosodia.NEUTRA_CALIDA, PresenceCopyKey.CALMA),
        PresenceMode.ALEGRIA_SUAVE: (1, 1, Expresion.SONRISA_LEVE, Prosodia.CALIDA, PresenceCopyKey.ALEGRIA_SUAVE),
        PresenceMode.ENTUSIASMO: (1, 2, Expresion.SONRISA_AMPLIA, Prosodia.ANIMADA, PresenceCopyKey.ENTUSIASMO),
        PresenceMode.TERNURA: (1, 0, Expresion.MIRADA_SUAVE, Prosodia.SUAVE_LENTA, PresenceCopyKey.TERNURA),
        PresenceMode.PREOCUPACION_SERENA: (-1, 1, Expresion.CENO_SUAVE, Prosodia.PAUSADA_BAJA, PresenceCopyKey.PREOCUPACION),
        PresenceMode.CONCENTRACION: (0, 2, Expresion.MIRADA_ATENTA, Prosodia.ENFOCADA, PresenceCopyKey.CONCENTRACION),
        PresenceMode.JUEGO: (1, 2, Expresion.BRILLO_TRAVIESO, Prosodia.LIGERA, PresenceCopyKey.JUEGO),
        PresenceMode.RECUPERACION: (0, 0, Expresion.PARPADOS_SUAVES, Prosodia.TRANQUILA_BAJA, PresenceCopyKey.RECUPERACION),
    }

    def test_derivaciones_exactas_del_anexo_a_sobre_los_22_estados(self) -> None:
        for modo, intensidad in sorted(CANONICOS, key=lambda p: (p[0].value, p[1])):
            val, ene, exp, pro, key = self.ESPERADO[modo]
            assert valencia_de(modo) == val, modo
            assert energia_de(modo) == ene, modo
            assert expresion_de(modo) is exp, modo
            assert prosodia_de(modo) is pro, modo
            assert copy_key_de(modo) is key, modo
            assert -1 <= valencia_de(modo) <= 1
            assert 0 <= energia_de(modo) <= 2
            assert 0 <= intensidad <= 3

    def test_reinicio_ok_existe_como_clave_pero_no_deriva_de_un_modo(self) -> None:
        assert PresenceCopyKey.REINICIO_OK.value == "reinicio_ok"
        derivadas = {copy_key_de(m) for m in MODOS}
        assert PresenceCopyKey.REINICIO_OK not in derivadas

    def test_toda_senal_de_modo_tiene_objetivo_y_las_de_calma_no(self) -> None:
        de_calma = {
            PresenceSignal.RESOLUCION,
            PresenceSignal.BAJADA_SOLICITADA,
            PresenceSignal.REINICIO,
        }
        for senal in PresenceSignal:
            objetivo = modo_objetivo_de(senal)
            if senal in de_calma:
                assert objetivo is None
            else:
                assert objetivo in NO_CALMA
        # Ningún objetivo es calma: subir a calma no existe; a calma se
        # LLEGA por resolución, decaimiento o expiración.
        assert PresenceMode.CALMA not in SENAL_A_MODO.values()


class TestTiposEstrictos:
    def test_intensidad_fuera_de_rango_no_construye(self) -> None:
        for mala in (-1, 4, 99):
            with pytest.raises(ValidationError):
                estado(PresenceMode.JUEGO, mala)

    def test_bool_no_es_intensidad(self) -> None:
        with pytest.raises(ValidationError):
            estado(PresenceMode.JUEGO, True)  # strict: bool ≠ int

    def test_modo_y_origen_cerrados(self) -> None:
        with pytest.raises(ValidationError):
            PresenceState(
                modo=123,
                intensidad=1,
                desde=T0,
                ultimo_impulso=T0,
                ultima_actividad=T0,
                origen=PresenceOrigin.INICIAL,
            )
        with pytest.raises(ValidationError):
            PresenceState(
                modo=PresenceMode.JUEGO,
                intensidad=1,
                desde=T0,
                ultimo_impulso=T0,
                ultima_actividad=T0,
                origen="me dio la gana",  # texto libre: JAMÁS
            )

    def test_campos_extra_prohibidos(self) -> None:
        with pytest.raises(ValidationError):
            PresenceState(
                modo=PresenceMode.CALMA,
                intensidad=0,
                desde=T0,
                ultimo_impulso=T0,
                ultima_actividad=T0,
                origen=PresenceOrigin.INICIAL,
                razon="texto libre",
            )

    def test_instante_naive_no_construye(self) -> None:
        with pytest.raises(ValidationError):
            estado(PresenceMode.CALMA, 0, desde=datetime(2026, 3, 14, 12, 0))
        with pytest.raises(ValidationError):
            estado_inicial(datetime(2026, 3, 14, 12, 0))

    def test_frozen_de_verdad(self) -> None:
        st = estado_inicial(T0)
        with pytest.raises(ValidationError):
            st.intensidad = 3

    def test_repr_y_str_seguros(self) -> None:
        st = estado(
            PresenceMode.PREOCUPACION_SERENA, 2,
            origen=PresenceOrigin.SENAL_DE_MAX,
        )
        for texto in (repr(st), str(st)):
            assert texto == "PresenceState(modo='preocupacion_serena', intensidad=2)"
            assert "origen" not in texto
            assert "2026" not in texto  # ni timestamps ni fechas


class TestDecaimiento:
    def test_599_no_600_si_1200_dos(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 3)
        assert avance_presencia(st, T0 + s(599)) == st
        a600 = avance_presencia(st, T0 + s(600))
        assert (a600.modo, a600.intensidad) == (PresenceMode.ENTUSIASMO, 2)
        assert a600.origen is PresenceOrigin.DECAIMIENTO
        a1200 = avance_presencia(st, T0 + s(1200))
        assert (a1200.modo, a1200.intensidad) == (PresenceMode.ENTUSIASMO, 1)

    def test_el_ancla_avanza_en_pasos_exactos(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 3)
        a600 = avance_presencia(st, T0 + s(600))
        assert a600.ultimo_impulso == T0 + s(600)
        # Tras el escalón, faltan otros 600 s completos para el siguiente.
        assert avance_presencia(a600, T0 + s(1199)) == a600
        a1200 = avance_presencia(a600, T0 + s(1200))
        assert (a1200.modo, a1200.intensidad) == (PresenceMode.ENTUSIASMO, 1)

    def test_decae_hasta_calma_canonica(self) -> None:
        st = estado(PresenceMode.JUEGO, 1)
        fin = avance_presencia(st, T0 + s(600))
        assert (fin.modo, fin.intensidad) == (PresenceMode.CALMA, 0)
        assert fin.origen is PresenceOrigin.DECAIMIENTO

    def test_un_salto_largo_colapsa_directo_a_calma(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 3)
        fin = avance_presencia(st, T0 + s(600 * 10))
        assert (fin.modo, fin.intensidad) == (PresenceMode.CALMA, 0)

    def test_calma_no_decae(self) -> None:
        st = estado_inicial(T0)
        assert avance_presencia(st, T0 + s(3600)) == st


class TestExpiracionPorInactividad:
    def test_7199_no_7200_si(self) -> None:
        st = estado_inicial(T0)
        assert avance_presencia(st, T0 + s(7199)) == st
        fin = avance_presencia(st, T0 + s(7200))
        assert (fin.modo, fin.intensidad) == (PresenceMode.CALMA, 0)
        assert fin.origen is PresenceOrigin.EXPIRACION

    def test_la_inactividad_gana_antes_que_el_decaimiento(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 2)
        fin = avance_presencia(st, T0 + s(INACTIVIDAD_MAX_S))
        assert fin.origen is PresenceOrigin.EXPIRACION


class TestTopeDePreocupacion:
    def test_1799_permanece_1800_expira(self) -> None:
        # `ultimo_impulso` reforzado para aislar el tope del decaimiento;
        # `desde` NO se refresca al reforzar: el tope corre desde la ENTRADA.
        st = estado(
            PresenceMode.PREOCUPACION_SERENA, 3, impulso=T0 + s(1500)
        )
        casi = avance_presencia(st, T0 + s(1799))
        assert (casi.modo, casi.intensidad) == (
            PresenceMode.PREOCUPACION_SERENA, 3,
        )
        fin = avance_presencia(st, T0 + s(1800))
        assert (fin.modo, fin.intensidad) == (PresenceMode.CALMA, 0)
        assert fin.origen is PresenceOrigin.TOPE_DE_MODO

    def test_el_refuerzo_no_extiende_el_tope(self) -> None:
        st = estado(PresenceMode.PREOCUPACION_SERENA, 3)
        reforzado = aplicar_senal(st, PresenceSignal.FRUSTRACION, T0 + s(300))
        assert reforzado.desde == T0  # la entrada al modo no cambia
        assert (reforzado.modo, reforzado.intensidad) == (
            PresenceMode.PREOCUPACION_SERENA, 3,
        )
        fin = avance_presencia(reforzado, T0 + s(1800))
        assert (fin.modo, fin.intensidad) == (PresenceMode.CALMA, 0)
        assert fin.origen is PresenceOrigin.TOPE_DE_MODO


class TestPermanenciaYSenales:
    def test_cambio_de_modo_5_bloqueado_6_permitido(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 2)
        bloqueado = aplicar_senal(st, PresenceSignal.CANSANCIO, T0 + s(5))
        assert (bloqueado.modo, bloqueado.intensidad) == (
            PresenceMode.ENTUSIASMO, 2,
        )
        assert bloqueado.ultima_actividad == T0 + s(5)  # el turno sí contó
        cambiado = aplicar_senal(st, PresenceSignal.CANSANCIO, T0 + s(6))
        assert (cambiado.modo, cambiado.intensidad) == (
            PresenceMode.TERNURA, 1,
        )
        assert cambiado.desde == T0 + s(6)

    def test_calma_inicial_responde_sin_espera(self) -> None:
        st = estado_inicial(T0)
        entra = aplicar_senal(st, PresenceSignal.LOGRO, T0)
        assert (entra.modo, entra.intensidad) == (PresenceMode.ENTUSIASMO, 1)

    def test_refuerzo_del_mismo_modo_siempre_permitido_y_saturado(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 2)
        r1 = aplicar_senal(st, PresenceSignal.LOGRO, T0 + s(5))
        assert (r1.modo, r1.intensidad) == (PresenceMode.ENTUSIASMO, 3)
        r2 = aplicar_senal(r1, PresenceSignal.LOGRO, T0 + s(10))
        assert r2.intensidad == 3  # techo duro: jamás 4

    def test_cada_senal_entra_a_su_modo_objetivo(self) -> None:
        st = estado_inicial(T0)
        for senal, objetivo in SENAL_A_MODO.items():
            nuevo = aplicar_senal(st, senal, T0 + s(60))
            assert (nuevo.modo, nuevo.intensidad) == (objetivo, 1), senal
            esperado = (
                PresenceOrigin.ACCION_CONFIRMADA
                if senal is PresenceSignal.ACCION_CONFIRMADA
                else PresenceOrigin.SENAL_DE_MAX
            )
            assert nuevo.origen is esperado

    def test_resolucion_bajada_y_reinicio_saltan_la_permanencia(self) -> None:
        st = estado(PresenceMode.PREOCUPACION_SERENA, 3)
        for senal, origen in (
            (PresenceSignal.RESOLUCION, PresenceOrigin.RESOLUCION),
            (PresenceSignal.BAJADA_SOLICITADA, PresenceOrigin.RESOLUCION),
            (PresenceSignal.REINICIO, PresenceOrigin.REINICIO),
        ):
            fin = aplicar_senal(st, senal, T0 + s(5))
            assert (fin.modo, fin.intensidad) == (PresenceMode.CALMA, 0)
            assert fin.origen is origen
            assert fin.ultima_actividad == T0 + s(5)

    def test_resolucion_sobre_calma_es_identidad_emocional(self) -> None:
        st = estado_inicial(T0)
        fin = aplicar_senal(st, PresenceSignal.RESOLUCION, T0 + s(30))
        assert (fin.modo, fin.intensidad) == (PresenceMode.CALMA, 0)
        assert fin.desde == T0  # no reinicia la antigüedad de la calma

    def test_turno_sin_senal_es_identidad_mas_actividad(self) -> None:
        st = estado(PresenceMode.TERNURA, 2)
        fin = aplicar_senal(st, None, T0 + s(45))
        assert (fin.modo, fin.intensidad, fin.desde, fin.origen) == (
            st.modo, st.intensidad, st.desde, st.origen,
        )
        assert fin.ultima_actividad == T0 + s(45)

    def test_senal_bloqueada_jamas_refuerza_otro_modo(self) -> None:
        # Un LOGRO durante preocupación temprana no sube la preocupación.
        st = estado(PresenceMode.PREOCUPACION_SERENA, 1)
        fin = aplicar_senal(st, PresenceSignal.LOGRO, T0 + s(3))
        assert (fin.modo, fin.intensidad) == (
            PresenceMode.PREOCUPACION_SERENA, 1,
        )


class TestRelojesHostiles:
    def test_retroceso_de_reloj_no_crea_intensidad_ni_estado_invalido(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 2)
        atras = T0 - s(3600)
        av = avance_presencia(st, atras)
        assert av == st  # tiempos negativos: ningún escalón
        ap = aplicar_senal(st, PresenceSignal.CANSANCIO, atras)
        assert ap == st  # identidad TOTAL: ni modo, ni intensidad, ni tiempos

    def test_instante_naive_degrada_a_calma_sin_lanzar(self) -> None:
        st = estado(PresenceMode.JUEGO, 3)
        naive = datetime(2026, 3, 14, 12, 30)
        av = avance_presencia(st, naive)
        assert (av.modo, av.intensidad) == (PresenceMode.CALMA, 0)
        ap = aplicar_senal(st, PresenceSignal.LOGRO, naive)
        assert (ap.modo, ap.intensidad) == (PresenceMode.CALMA, 0)

    def test_zonas_horarias_equivalentes_dan_el_mismo_resultado(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 3)
        instante_utc = T0 + s(600)
        cdmx = timezone(timedelta(hours=-6))
        instante_cdmx = instante_utc.astimezone(cdmx)
        assert avance_presencia(st, instante_utc) == avance_presencia(
            st, instante_cdmx
        )
        nuevo = aplicar_senal(st, PresenceSignal.LOGRO, instante_cdmx)
        assert nuevo.ultima_actividad.tzinfo == timezone.utc  # normalizado

    def test_cruzar_la_medianoche_no_reinicia_nada(self) -> None:
        # El corte diario NO existe (v1.2 §2.2): solo aplican los umbrales.
        noche = datetime(2026, 3, 14, 23, 55, 0, tzinfo=timezone.utc)
        st = estado(PresenceMode.CONCENTRACION, 2, desde=noche)
        madrugada = noche + s(600)  # 00:05 del día siguiente
        fin = avance_presencia(st, madrugada)
        assert (fin.modo, fin.intensidad) == (PresenceMode.CONCENTRACION, 1)


class TestMilSenalesAlternadas:
    def test_nunca_sale_del_espacio_canonico_ni_salta_escalones(self) -> None:
        ciclo = (
            PresenceSignal.LOGRO,
            PresenceSignal.FRUSTRACION,
            PresenceSignal.CANSANCIO,
            PresenceSignal.PETICION_DE_JUEGO,
            None,
            PresenceSignal.RESOLUCION,
            PresenceSignal.ACCION_CONFIRMADA,
            PresenceSignal.PETICION_DE_ENFOQUE,
            PresenceSignal.PETICION_DE_PAUSA,
            PresenceSignal.REINICIO,
        )
        st = estado_inicial(T0)
        instante = T0
        for paso in range(1000):
            instante = instante + s(37)
            st = avance_presencia(st, instante)
            assert (st.modo, st.intensidad) in CANONICOS
            previo = st
            st = aplicar_senal(st, ciclo[paso % len(ciclo)], instante)
            assert (st.modo, st.intensidad) in CANONICOS
            # Un turno mueve la intensidad a lo sumo un escalón (las señales
            # de calma pueden bajar más: cierran, no escalan).
            if st.modo is previo.modo:
                assert abs(st.intensidad - previo.intensidad) <= 1
            else:
                assert st.intensidad in (0, 1)


class TestDeterminismoEIdempotencia:
    def test_mismas_entradas_mismo_resultado(self) -> None:
        st = estado(PresenceMode.TERNURA, 2)
        t = T0 + s(601)
        assert avance_presencia(st, t) == avance_presencia(st, t)
        assert aplicar_senal(st, PresenceSignal.CANSANCIO, t) == aplicar_senal(
            st, PresenceSignal.CANSANCIO, t
        )

    def test_avance_es_idempotente_en_el_mismo_instante(self) -> None:
        t = T0 + s(1300)
        for st in (
            estado(PresenceMode.ENTUSIASMO, 3),
            estado(PresenceMode.JUEGO, 1),
            estado_inicial(T0),
        ):
            una = avance_presencia(st, t)
            assert avance_presencia(una, t) == una

    def test_reinicio_es_idempotente(self) -> None:
        st = estado(PresenceMode.PREOCUPACION_SERENA, 3)
        t = T0 + s(90)
        una = aplicar_senal(st, PresenceSignal.REINICIO, t)
        dos = aplicar_senal(una, PresenceSignal.REINICIO, t)
        assert (una.modo, una.intensidad) == (dos.modo, dos.intensidad) == (
            PresenceMode.CALMA, 0,
        )


class TestApagado:
    def test_disabled_recorre_el_pipeline_y_termina_en_calma(self) -> None:
        t = T0 + s(120)
        for modo, intensidad in sorted(
            CANONICOS, key=lambda p: (p[0].value, p[1])
        ):
            st = estado(modo, intensidad)
            av = avance_presencia(st, t, enabled=False)
            assert (av.modo, av.intensidad) == (PresenceMode.CALMA, 0)
            for senal in (*PresenceSignal, None):
                ap = aplicar_senal(st, senal, t, enabled=False)
                assert (ap.modo, ap.intensidad) == (PresenceMode.CALMA, 0)

    def test_disabled_no_pierde_la_actividad(self) -> None:
        st = estado(PresenceMode.JUEGO, 2)
        ap = aplicar_senal(st, PresenceSignal.LOGRO, T0 + s(90), enabled=False)
        assert ap.ultima_actividad == T0 + s(90)


class TestAuditoriaCanonicidad:
    """Correcciones de la auditoría C11.1: el modelo mismo rechaza los 10
    estados no canónicos y las transiciones jamás salen del espacio."""

    def test_los_10_estados_no_canonicos_no_construyen(self) -> None:
        rechazados = 0
        for intensidad in (1, 2, 3):
            with pytest.raises(ValidationError):
                estado(PresenceMode.CALMA, intensidad)
            rechazados += 1
        for modo in NO_CALMA:
            with pytest.raises(ValidationError):
                estado(modo, 0)
            rechazados += 1
        assert rechazados == 10

    def test_avance_y_aplicar_jamas_devuelven_no_canonico(self) -> None:
        instantes = (0, 59, 60, 599, 600, 1799, 1800, 7199, 7200, -3600)
        for modo, intensidad in sorted(
            CANONICOS, key=lambda p: (p[0].value, p[1])
        ):
            st = estado(modo, intensidad)
            for delta in instantes:
                t = T0 + s(delta)
                av = avance_presencia(st, t)
                assert (av.modo, av.intensidad) in CANONICOS
                for senal in (*PresenceSignal, None):
                    ap = aplicar_senal(st, senal, t)
                    assert (ap.modo, ap.intensidad) in CANONICOS


class TestAuditoriaAvancePrevio:
    """Defecto 3: la señal se aplica sobre el estado YA avanzado."""

    def test_senal_del_mismo_modo_aplica_primero_el_decaimiento(self) -> None:
        tres = estado(PresenceMode.ENTUSIASMO, 3)
        r600 = aplicar_senal(tres, PresenceSignal.LOGRO, T0 + s(600))
        # 3 −1 (decae) +1 (refuerza) = 3: el techo no se supera jamás.
        assert (r600.modo, r600.intensidad) == (PresenceMode.ENTUSIASMO, 3)
        r1200 = aplicar_senal(tres, PresenceSignal.LOGRO, T0 + s(1200))
        # 3 −2 +1 = 2: sin avance previo habría quedado en 3 obsoleto.
        assert (r1200.modo, r1200.intensidad) == (PresenceMode.ENTUSIASMO, 2)
        dos = estado(PresenceMode.ENTUSIASMO, 2)
        r = aplicar_senal(dos, PresenceSignal.LOGRO, T0 + s(600))
        # 2 −1 +1 = 2 (no 3): prueba el ORDEN decaimiento → señal.
        assert (r.modo, r.intensidad) == (PresenceMode.ENTUSIASMO, 2)

    def test_estado_inactivo_mas_senal_no_conserva_intensidad(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 3)
        r = aplicar_senal(st, PresenceSignal.LOGRO, T0 + s(7200))
        # Expira a calma/0 y la entrada al modo queda bloqueada por la
        # permanencia de la calma recién entrada: nada hereda el 3 viejo.
        assert (r.modo, r.intensidad) == (PresenceMode.CALMA, 0)

    def test_preocupacion_vencida_mas_frustracion_no_elude_el_tope(self) -> None:
        st = estado(
            PresenceMode.PREOCUPACION_SERENA, 3, impulso=T0 + s(1500)
        )
        r = aplicar_senal(st, PresenceSignal.FRUSTRACION, T0 + s(1800))
        assert (r.modo, r.intensidad) == (PresenceMode.CALMA, 0)

    def test_turno_none_tras_600_refleja_decaimiento_y_actividad(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 2)
        r = aplicar_senal(st, None, T0 + s(600))
        assert (r.modo, r.intensidad) == (PresenceMode.ENTUSIASMO, 1)
        assert r.ultima_actividad == T0 + s(600)


class TestAuditoriaRetroceso:
    """Defecto 4: reloj hacia atrás con TODAS las familias de señal."""

    def test_toda_senal_con_reloj_atras_es_identidad_total(self) -> None:
        st = estado(PresenceMode.ENTUSIASMO, 2)
        atras = T0 - s(1)
        for senal in (*PresenceSignal, None):
            r = aplicar_senal(st, senal, atras)
            assert r == st, senal  # ni intensidad, ni modo, ni timestamps
            assert r.ultima_actividad == st.ultima_actividad
        assert avance_presencia(st, atras) == st

    def test_reloj_atras_desactivado_da_calma_sin_inventar_tiempo(self) -> None:
        st = estado(PresenceMode.JUEGO, 3)
        atras = T0 - s(60)
        r = aplicar_senal(st, PresenceSignal.PETICION_DE_JUEGO, atras, enabled=False)
        assert (r.modo, r.intensidad) == (PresenceMode.CALMA, 0)
        assert r.ultima_actividad == st.ultima_actividad
        assert r.desde == st.desde


class TestAuditoriaTiposYTablas:
    """Defectos 2 y 5: sin coerción de tipos; tablas inmutables."""

    def test_canonicalizar_no_coerciona_intensidades(self) -> None:
        for mala in (True, False, "2", 2.5, None):
            assert canonicalizar(PresenceMode.JUEGO, mala) == (
                PresenceMode.CALMA, 0,
            ), repr(mala)
        # Un entero REAL sí funciona y se satura.
        assert canonicalizar(PresenceMode.JUEGO, 2) == (PresenceMode.JUEGO, 2)
        assert canonicalizar(PresenceMode.JUEGO, 99) == (PresenceMode.JUEGO, 3)

    def test_canonicalizar_no_coerciona_modos(self) -> None:
        for malo in ("juego", 3, None, PresenceSignal.LOGRO, TurnTone.INFORMA):
            assert canonicalizar(malo, 2) == (PresenceMode.CALMA, 0), repr(malo)

    def test_mutar_senal_a_modo_es_imposible(self) -> None:
        with pytest.raises(TypeError):
            SENAL_A_MODO[PresenceSignal.LOGRO] = PresenceMode.CALMA  # type: ignore[index]
        with pytest.raises(TypeError):
            del SENAL_A_MODO[PresenceSignal.LOGRO]  # type: ignore[attr-defined]

    def test_ninguna_tabla_filtra_referencias_mutables(self) -> None:
        from types import MappingProxyType

        from asuna.core.presence import engine

        for tabla in (
            engine.SENAL_A_MODO,
            engine._SENALES_DE_CALMA,
            engine._VALENCIA,
            engine._ENERGIA,
            engine._EXPRESION,
            engine._PROSODIA,
            engine._COPY_KEY,
        ):
            assert isinstance(tabla, MappingProxyType)


class TestTurnToneCompleto:
    def test_valores_exactos_y_familias(self) -> None:
        assert {t.value for t in TurnTone} == {
            # Sin prefijo afectivo por defecto (addendum §6; C11.6):
            "informa", "confirma", "error", "rechaza", "guarda", "cierre",
            # Familias afectivas de la matriz cerrada:
            "celebra", "acompana", "enfoca", "juguetea",
        }


class TestPureza:
    FUENTES = (
        REPO / "src" / "asuna" / "core" / "presence" / "__init__.py",
        REPO / "src" / "asuna" / "core" / "presence" / "models.py",
        REPO / "src" / "asuna" / "core" / "presence" / "engine.py",
    )
    PROHIBIDOS = (
        "PySide6",
        "qasync",
        "asuna.storage",
        "asuna.llm",
        "asuna.persona",
        "asuna.interfaces",
        "sqlite",
    )

    def test_cero_dependencias_prohibidas_en_las_fuentes(self) -> None:
        for fuente in self.FUENTES:
            texto = fuente.read_text(encoding="utf-8")
            for prohibido in self.PROHIBIDOS:
                assert prohibido not in texto, f"{fuente.name}: {prohibido}"

    def test_importar_el_paquete_no_tiene_efectos_secundarios(self) -> None:
        codigo = (
            "import sys, json\n"
            "import asuna.core.presence\n"
            "cargados = [m for m in sys.modules if any(p in m for p in ("
            "'PySide6', 'qasync', 'asuna.storage', 'asuna.llm', "
            "'asuna.persona', 'asuna.interfaces'))]\n"
            "print(json.dumps(cargados))\n"
        )
        proceso = subprocess.run(
            [sys.executable, "-c", codigo],
            capture_output=True,
            text=True,
            cwd=REPO,
            timeout=60,
        )
        assert proceso.returncode == 0, proceso.stderr
        assert json.loads(proceso.stdout.strip()) == []
