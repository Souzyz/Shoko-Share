# Procedencia de los assets de icono de ASUNA (C10.6)

Los assets de esta carpeta derivan de los tres retratos de icono **P6**
aprobados y congelados por el usuario y Pixel (identidad visual vinculante
v1.1 + addendum P1: misma ASUNA serena en los tres; el estado técnico jamás
cambia el rostro, solo el halo). Los originales canónicos viven FUERA del
repositorio, custodiados por el usuario; el repositorio conserva copias
byte-idénticas en `packaging/iconos/`, verificadas por hash en la suite.

| Maestro (1254×1254, PNG RGBA) | SHA-256 |
| --- | --- |
| `asuna_icono_normal_1254.png` | `839A14936588B666254FFDDFFD358CF437244716ABE36E24888FAA29C6DABDAA` |
| `asuna_icono_atencion_1254.png` | `819257DED202BEFA4ECDF1104C154131F4808E6D8B38D46BC16E2B13ABA66928` |
| `asuna_icono_sin_conexion_1254.png` | `4FAA5B23894ADF40E29DA9D8C055E42148F27890270350CE014EF01AE2A62D15` |

## Qué contiene esta carpeta

- `iconos/asuna_icono_normal_{256,128,64,48,40,32,24,20,16}.png` — el sistema
  multirresolución del icono Windows (estado normal).
- `iconos/asuna_icono_atencion_256.png`, `iconos/asuna_icono_sin_conexion_256.png`
  — estados de interfaz. Solo se conectan a fuentes honestas ya existentes
  (`MainWindow.set_ember`); «atención» queda empaquetado para cuando exista
  una fuente honesta que lo emita hacia el icono.
- `asuna.ico` — icono multiframe REAL con los nueve tamaños: frames PNG para
  256 y 128 y frames BMP de 32 bits (con máscara AND) para 64–16. Verificado
  por parseo en la suite: no es un PNG renombrado.

## Honestidad del pipeline

Los tamaños se producen con `packaging/generar_iconos.py` (PySide6 fijado,
determinista, sin red) por **reducción optimizada, no por redibujo manual**:

- 256–48 px: reducción suave en espacio premultiplicado (sin halos, sin
  fringe, sin contaminación de color hacia el fondo transparente).
- 40–16 px: optimización específica del rango — sobremuestreo 4×, realce leve
  de saturación/contraste solo en píxeles visibles y limpieza de alpha
  (residuos < 40 se eliminan; > 215 se consolidan). A 16 px sobreviven la
  silueta circular, el contraste, el bloque ember del cabello y el punto
  cobre de la horquilla; NO se afirma que una reducción equivalga a un
  redibujo píxel a píxel.

Sin texto, sin fondo opaco, sin chroma verde. Regeneración:

    python packaging/generar_iconos.py
