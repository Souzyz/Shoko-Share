"""La memoria que comparten el iPhone, la Mac, la PC y la Raspberry.

La Raspberry guarda la copia principal; cada aparato tiene la suya, funciona sin
conexión y se pone al día cuando vuelve. El servidor no junta nada: si dos
aparatos cambiaron lo mismo, el segundo recibe lo que hay, lo junta con lo suyo
y lo vuelve a mandar. Así hay una sola regla para juntar, la de cada app.

- `store`: qué hay, qué cambió, qué se borró.
- `files`: fotos, PDF y notas de voz, cifrados en disco.
- `devices`: una clave por aparato.
- `bridge`: los recuerdos de `memories` entran y salen de lo compartido.
- `peer`: un aparato con esta misma base que copia a la Raspberry, como la PC.
- `backup`: el respaldo diario.
"""
