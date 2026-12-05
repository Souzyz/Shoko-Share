# Tipografía matemática local

Dependencias fijadas y utilizadas sin modificar su código:

- Ziamath 0.13 — https://github.com/cdelker/ziamath — MIT.
- Ziafont 0.11 — https://github.com/cdelker/ziafont — MIT.
- latex2mathml 3.81.1 — https://github.com/roniemartinez/latex2mathml — MIT.

Las distribuciones instaladas conservan sus avisos. El spec de PyInstaller
incluye tanto los datos como los metadatos/licencias de estos paquetes.

Las fuentes y tablas tienen avisos propios:

- STIX Two Math: STIX Fonts Project Authors; SIL Open Font License 1.1.
  https://github.com/stipub/stixfonts
- DejaVu Sans: avisos Bitstream Vera/DejaVu/Arev conservados en la propia
  fuente y extraídos en `MATH_FONT_LICENSES.txt`.
  https://dejavu-fonts.github.io/License.html
- `unimathsymbols.txt`: © 2011 Günter Milde, LPPL 1.3 o posterior según su
  cabecera, conservada íntegramente con el archivo del paquete.
  https://www.latex-project.org/lppl/

Renderiza únicamente trazados SVG locales de las fórmulas admitidas. No usa
servicios web, un navegador ni una instalación externa de LaTeX.
