"""Criterios de aceptación de la propuesta para «clave:». NO implementada.

Revisión de Pixel, punto 6. La propuesta anterior (dejar pasar el valor si es
corto y alfabético) queda **rechazada**: una contraseña puede ser `girasol` o
`abc`, y ninguna regla de longitud o complejidad puede volverlas seguras.

La propuesta vigente es una **política de degradación** acotada al rótulo
ambiguo, descrita en `docs/propuestas_cerebro_local.md`:

- Rótulos inequívocos (`contraseña`, `password`, `passwd`, `token`, `secret`,
  `api_key`, `apikey`) y secretos conocidos: **nada cambia**. Se rechaza el
  intercambio, como hoy.
- Rótulo ambiguo (`clave`): el intercambio **sí se guarda**, con el valor
  candidato redactado y una marca tipada. Nunca se persiste el posible
  secreto, y la conversación deja de perder el turno entero.

Lo que hay aquí son **esqueletos de especificación**: cada criterio pendiente
termina en `raise NotImplementedError`. No son pruebas de aceptación
ejecutables, y quitarles la marca no las haría pasar: habría que escribir sus
cuerpos, y antes de eso habría que delimitar qué es «el valor sensible» cuando
la contraseña tiene varias palabras («mi clave: casa azul grande»), cuando hay
varios rótulos en el mismo turno y cuando el valor lleva puntuación. Nada de
eso está decidido, así que la degradación no se implementa ni se aprueba
todavía y la protección productiva vigente se conserva.

Lo que sí se comprueba hoy, y pasa, es que la propuesta no afloja lo
inequívoco.
"""

from __future__ import annotations

import pytest

from asuna.security.redaction import contains_secret_material

PENDIENTE = pytest.mark.skip(
    reason="especificacion de la politica de degradacion para «clave:»; "
           "requiere aprobar el cambio de contrato de sesion")

# Lo que la política NO puede aflojar. Esto se comprueba hoy y pasa hoy.
INEQUIVOCOS = (
    "mi contraseña: girasol",
    "mi contraseña: abc",
    "password: sol",
    "api_key: sk-abcdefghijklmnop",
    "token=abcdef123456",
    "Authorization: Bearer abcdefghijklmnop",
)

# Ambiguo: puede ser frase hecha o contraseña. La política los degrada, no los
# declara limpios.
AMBIGUOS = (
    "La clave: actuar rápido antes de que la mancha seque.",
    "Mi clave: paciencia.",
    "clave = constancia",
    "clave: girasol",
)


class TestLoQueLaPropuestaNoAfloja:
    """Se comprueba hoy: la propuesta deja intacto lo inequívoco."""

    @pytest.mark.parametrize("texto", INEQUIVOCOS)
    def test_los_rotulos_inequivocos_siguen_bloqueando(self, texto: str) -> None:
        assert contains_secret_material(texto) is True

    def test_ninguna_regla_de_longitud_o_complejidad(self) -> None:
        """La propuesta rechazada dejaba pasar `girasol` por corta y
        alfabética. Aquí se deja constancia de que eso no vuelve."""
        cortas_y_alfabeticas = ("mi contraseña: abc", "password: sol",
                                "mi contraseña: girasol")
        for texto in cortas_y_alfabeticas:
            assert contains_secret_material(texto) is True, texto


class TestPoliticaDeDegradacion:
    """Especificación pendiente de aprobación."""

    @PENDIENTE
    @pytest.mark.parametrize("texto", AMBIGUOS)
    def test_el_intercambio_ambiguo_si_se_guarda(self, texto: str) -> None:
        """Hoy se pierde el turno entero; con la política se guarda."""
        raise NotImplementedError

    @PENDIENTE
    @pytest.mark.parametrize("texto", AMBIGUOS)
    def test_el_valor_candidato_no_se_persiste_nunca(self, texto: str) -> None:
        """Lo guardado no puede contener el valor que seguía al rótulo."""
        raise NotImplementedError

    @PENDIENTE
    def test_el_resto_del_turno_sobrevive(self) -> None:
        """«La clave: actuar rápido antes de que la mancha seque» conserva
        todo menos el valor: la continuidad no se rompe."""
        raise NotImplementedError

    @PENDIENTE
    def test_queda_una_marca_tipada_de_la_degradacion(self) -> None:
        """El resultado dice que se guardó con una parte oculta; no se hace en
        silencio."""
        raise NotImplementedError

    @PENDIENTE
    @pytest.mark.parametrize("texto", INEQUIVOCOS)
    def test_los_inequivocos_no_se_degradan_sino_que_se_rechazan(self, texto: str) -> None:
        """`contraseña` es un rótulo explícito: no se debilita junto a `clave`."""
        raise NotImplementedError

    @PENDIENTE
    def test_un_secreto_conocido_se_rechaza_aunque_venga_con_clave(self) -> None:
        """La clave maestra registrada bloquea, esté donde esté."""
        raise NotImplementedError

    @PENDIENTE
    def test_no_se_reescribe_para_esquivar_la_validacion(self) -> None:
        """El texto degradado no vuelve a pasar por el detector para «colarse»:
        la degradación es una rama explícita, no un reintento."""
        raise NotImplementedError

    @PENDIENTE
    def test_varios_rotulos_en_el_mismo_turno(self) -> None:
        """«mi clave: paciencia y mi contraseña: girasol» contiene uno ambiguo
        y uno inequívoco: manda el inequívoco, se rechaza."""
        raise NotImplementedError
