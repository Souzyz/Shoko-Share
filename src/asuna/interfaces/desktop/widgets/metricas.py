"""Métricas compartidas de la composición Desktop (Brasa 2.1). PURO.

Sin Qt: solo aritmética de layout, para que la geometría se pueda probar sin
pintar y para que las cinco superficies hablen el MISMO idioma. Antes cada
vista repetía sus márgenes, su ancho de columna y su umbral de riel, así que
«responsive» significaba una cosa distinta en cada pantalla.

Tres rangos declarados por ancho de VENTANA (no de widget):

- **compacto** (<1200): riel en iconos; márgenes cortos. Es 900×600, una
  resolución soportada de pleno derecho, no una vista degradada.
- **medio** (<1500): riel con etiquetas; márgenes intermedios. Es 1366×768.
- **amplio** (≥1500): la composición respira. Es 1920×1080.

El umbral de 1200 es el mismo que ya usaba la ventana para plegar el riel: aquí
queda declarado una sola vez en lugar de repetido.
"""

from __future__ import annotations

COMPACTO = 1200   # por debajo: riel en iconos
MEDIO = 1500      # por debajo: riel con etiquetas, márgenes intermedios

RANGO_COMPACTO = "compacto"
RANGO_MEDIO = "medio"
RANGO_AMPLIO = "amplio"

# Anchos máximos de lectura (columna de contenido, hilo y confirmación).
COLUMNA_MAX = 960
HILO_MAX = 760
CONFIRMACION_MAX = 640

# Riel de navegación.
RIEL_ICONOS = 64
RIEL_EXPANDIDO = 232

# Objetivos táctiles y alturas de acción.
OBJETIVO_MINIMO = 32     # cualquier control interactivo
ALTURA_PRIMARIA = 36     # acción primaria de un contexto

_MARGEN_LATERAL = {RANGO_COMPACTO: 24, RANGO_MEDIO: 40, RANGO_AMPLIO: 48}
_MARGEN_SUPERIOR = {RANGO_COMPACTO: 32, RANGO_MEDIO: 48, RANGO_AMPLIO: 56}
_MARGEN_INFERIOR = {RANGO_COMPACTO: 16, RANGO_MEDIO: 20, RANGO_AMPLIO: 24}
_ESPACIO_COLUMNA = {RANGO_COMPACTO: 10, RANGO_MEDIO: 14, RANGO_AMPLIO: 16}
# Aire entre turnos del hilo. Es MÁS que el de una columna cualquiera: en una
# conversación, el hueco es lo que separa una voz de la otra. Su consumidor es
# el layout del hilo en la vista de Conversación.
_RITMO_HILO = {RANGO_COMPACTO: 18, RANGO_MEDIO: 24, RANGO_AMPLIO: 28}
# Relleno interior de tarjeta (horizontal, vertical). El compacto es apretado
# a propósito: a 900×600 esos píxeles deciden si la acción de la superficie
# queda entera dentro del viewport inicial.
_RELLENO_TARJETA = {
    RANGO_COMPACTO: (16, 12), RANGO_MEDIO: (22, 18), RANGO_AMPLIO: (24, 20),
}

ANCHO_MINIMO_COLUMNA = 200


def rango(ancho_ventana: int) -> str:
    if ancho_ventana < COMPACTO:
        return RANGO_COMPACTO
    if ancho_ventana < MEDIO:
        return RANGO_MEDIO
    return RANGO_AMPLIO


def riel_colapsado(ancho_ventana: int) -> bool:
    return rango(ancho_ventana) == RANGO_COMPACTO


def ancho_riel(ancho_ventana: int) -> int:
    return RIEL_ICONOS if riel_colapsado(ancho_ventana) else RIEL_EXPANDIDO


def margen_lateral(ancho_ventana: int) -> int:
    return _MARGEN_LATERAL[rango(ancho_ventana)]


def margen_superior(ancho_ventana: int) -> int:
    return _MARGEN_SUPERIOR[rango(ancho_ventana)]


def margen_inferior(ancho_ventana: int) -> int:
    return _MARGEN_INFERIOR[rango(ancho_ventana)]


def espacio_columna(ancho_ventana: int) -> int:
    return _ESPACIO_COLUMNA[rango(ancho_ventana)]


def ritmo_hilo(ancho_ventana: int) -> int:
    """Aire entre turnos de la conversación, por rango de ventana."""
    return _RITMO_HILO[rango(ancho_ventana)]


def relleno_tarjeta(ancho_ventana: int) -> tuple[int, int]:
    return _RELLENO_TARJETA[rango(ancho_ventana)]


def ancho_columna(ancho_ventana: int, *, maximo: int = COLUMNA_MAX) -> int:
    """Ancho ÚTIL de la columna de contenido: lo que queda tras el riel y los
    márgenes, acotado por el máximo de lectura."""
    disponible = (
        ancho_ventana - ancho_riel(ancho_ventana)
        - 2 * margen_lateral(ancho_ventana)
    )
    return max(ANCHO_MINIMO_COLUMNA, min(maximo, disponible))


def ancho_confirmacion(ancho_ventana: int) -> int:
    """La tarjeta de confirmación nunca toca los bordes de la columna."""
    return min(
        CONFIRMACION_MAX, max(ANCHO_MINIMO_COLUMNA, ancho_columna(ancho_ventana) - 32)
    )
