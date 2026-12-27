# Shoko (ASUNA)

Asistente personal de escritorio en Python 3.12 + PySide6. `asuna` es el nombre
técnico del paquete. Esta es una copia de demostración: se omitieron la
persona real, la documentación interna, las integraciones con cuentas y los
scripts de QA de escritorio. La persona incluida es un ejemplo genérico.

## Instalación

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
export QT_QPA_PLATFORM=offscreen
.venv/bin/python -m pytest tests/test_context_assembler.py -q
```

Copia `.env.example` a `.env` y pon tus propias claves si quieres usar
proveedores externos. `data/` y `.env` nunca se versionan.

## La app del iPhone

`asuna glasses serve` atiende a la app: platicar con Shoko, ver y corregir lo que
recuerda, y preguntarle por una foto del iPhone o de las gafas. Todo va en la misma
plática, la de `ASUNA_GLASSES__SESSION_ID`. Desde el teléfono no hay Manos ni
recordatorios: si se le pide uno, Shoko dice que no quedó guardado.

1. `asuna glasses token` imprime una clave. Ponla en `.env` como
   `ASUNA_GLASSES__TOKEN` y en el iPhone.
2. `asuna glasses serve` escucha en `127.0.0.1:8787`, sin cifrar.
3. En la Raspberry, `tailscale serve --bg 8787` lo publica con HTTPS solo para
   tus propios dispositivos.

Sin clave maestra (`ASUNA_MASTER_KEY`) el chat funciona, pero sin recuerdos.
`GET /v1/gafas/estado` dice qué hay: `photos`, `chat` y `memories`.

### Platicar

```bash
curl https://TU-RASPBERRY.ts.net/v1/shoko/mensajes \
  -H "Authorization: Bearer $CLAVE" -H "Content-Type: application/json" \
  -d '{"message_id":"<UUID nuevo>","text":"recuerda que me gusta el té"}'
```

La respuesta trae `status`, `text` y `mood`. Con `"spoken": true` Shoko contesta corto y
sin Markdown, porque se va a leer en voz alta. Si quiere recordar algo llega aparte, en
`proposal`, y no se guarda hasta mandar `{"id", "version", "accept"}` a
`/v1/shoko/propuestas`. Un dato muy personal contesta `confirmar` con otra propuesta, que
pide un segundo sí. `"suggest_memory": false` evita que Shoko proponga por su cuenta, y sus
ideas no pasan de dos por hora; lo que se le pide recordar no tiene ese límite.

Con `"company": true`, porque alguien más va a oír la respuesta, Shoko no dice nada privado.
Lo que contesta sin usar el modelo trae `"fixed": true`: puede leer recuerdos, así que con
alguien más no se dice en voz alta.

Con cada pregunta el modelo recibe qué hora es (en `ASUNA_TIMEZONE`), de qué día son los
mensajes anteriores y lo que sigue en su semana, si el iPhone ya la mandó. La semana no se
manda con `"company": true`.

Cuando el farol no entiende algo, lo manda con `"lantern"`: qué oyó su otro oído, lo último
que se dijo ahí y qué tiene puesto. Si era un pedido, Shoko contesta solo «farol: apaga la luz
a las 22:00» y el farol lo hace. Esas órdenes se guardan para que sepa qué pidió, pero no se
le mandan al modelo cuando pregunta otro aparato.

La app hace lo mismo con `"app"`: lo último que apuntó y lo que contestó sin el modelo. Si era un
pedido, Shoko contesta solo «ficha: {"wish":"remind","what":"comprar la leche","when":"hoy a las
6"}», con pedazos de lo que se dijo; la app revisa que así sea, saca la fecha y lo hace, y antes de
mover o quitar algo pregunta. `wish` es `remind`, `schedule`, `note`, `rename`, `move`, `remove` o
`undo`; lo demás (`what`, `about`, `when`, `who`, `place`, `question`) va solo si hace falta.

### Lo que recuerda

| Ruta | Qué hace |
|---|---|
| `GET /v1/shoko/recuerdos` | La lista. Los privados llegan con `text` vacío (`null`) |
| `POST /v1/shoko/recuerdos/ver` | Enseña uno privado |
| `POST /v1/shoko/recuerdos/corregir` | Cambia el texto por el de `text` |
| `POST /v1/shoko/recuerdos/olvidar` | Lo borra |

Las tres últimas reciben el `id` y la `version` de la lista. Ver y corregir contestan
`confirmar` si hace falta repetir la petición con `"sure": true`.

### Una sola memoria

El iPhone, la Mac, la PC y la Raspberry tienen cada uno su copia y funcionan sin
conexión. La Raspberry guarda la principal: cuando un aparato vuelve, trae lo que
cambió y manda lo suyo. Si dos cambiaron lo mismo, el segundo recibe lo que hay, lo
junta y lo vuelve a mandar; lo borrado gana siempre. Hace falta la clave maestra.

Cada aparato entra con su propia clave, que se puede quitar sin tocar a los demás. La
de `ASUNA_GLASSES__TOKEN` sirve para platicar, pero no para copiar la memoria.

```bash
asuna memoria aparato nuevo "iPhone" --tipo iphone   # iphone, mac, pc o farol
asuna memoria aparato quitar "iPhone"
asuna memoria estado
```

| Ruta | Qué hace |
|---|---|
| `GET /v1/memoria/estado` | La época, el último cambio y qué clases de cosas entiende |
| `GET /v1/memoria/cambios?desde=N` | Lo que cambió después de N. Con `espera=25`, contesta en cuanto haya algo |
| `POST /v1/memoria/cosas` | Manda hasta 200 cosas (`things`) y borra por id (`gone`) |
| `HEAD`, `GET`, `PUT /v1/memoria/archivos/<sha256>` | Fotos, PDF y notas de voz, hasta 100 MB |
| `GET /v1/memoria/respaldo` | El último respaldo, para tener otra copia |
| `GET /v1/memoria/hoy?dia=2027-01-08` | Clases, entregas y si trae las gafas. También para el farol |
| `GET /v1/memoria/yo` | De qué aparato es la clave. También para el farol |

Cada cosa lleva `kind`, `id`, `body` (el JSON del aparato, como texto) y `base`: el
cambio sobre el que se hizo, 0 si es nueva. Contesta `ok`, `conflict` con lo que hay,
`gone`, `no_file` si falta subir su archivo, o `refused`. Si la época cambió, porque se
restauró un respaldo, el aparato vuelve a comparar todo.

Nada marcado `isPrivate` entra. Los recuerdos privados que se dijeron en la PC llegan
sin texto al iPhone y a la Mac; para verlos se piden uno por uno. Lo que se dijo en el
iPhone o en la Mac se ve completo en los dos.

En la PC, con `ASUNA_SHARED_MEMORY__SERVER` y `ASUNA_SHARED_MEMORY__KEY`:

```bash
asuna memoria sincronizar --ensayo   # solo dice cuántos recuerdos entrarían
asuna memoria sincronizar            # la primera vez guarda antes una copia de la base
asuna memoria sincronizar --seguir   # se queda al día
```

Dos recuerdos que dicen lo mismo quedan en uno, el más viejo.

El respaldo se hace cada noche con `ASUNA_SHARED_MEMORY__BACKUP_DIR`, mejor en otro
disco, y `ASUNA_SHARED_MEMORY__BACKUP_KEY`, que se crea con `asuna memoria respaldo
clave`. Guarda esa clave también fuera de la Raspberry: sin ella no se abre. En una
Raspberry nueva, con el servicio apagado:

```bash
asuna memoria respaldo restaurar /media/usb/shoko-2027-01-08-0400.respaldo --clave-en ~/clave
```

#### Sus apuntes

Al platicar con clave maestra, Shoko busca la pregunta en las clases que grabó, los
archivos del maestro, sus documentos de estudio y sus tarjetas. Al modelo le llegan hasta
cuatro pedazos con su origen, y solo si vienen al caso. Buscar no gasta: es por palabras,
aquí mismo, y el índice nunca toca el disco. Se arma al prender el servicio, para que no
lo espere la primera pregunta. No entran sus notas, fotos y audios personales, y con
alguien más oyendo no se busca nada.

#### La misma plática en todos los aparatos

Cada aparato manda lo que se le dijo a Shoko ahí, un paquete por día (`talk`), y los demás
lo ven en su plática. Cada quien escribe solo lo suyo, así que nada se pisa. Borrarla en
uno la borra en todos. No viaja lo que cita chats de otras personas. La PC guarda su copia
desde la primera sincronización; para que su ventana la enseñe falta conectarla ahí.

### Fotos

Una foto solo se conversa: no puede crear recuerdos y no se guarda.

```bash
curl https://TU-RASPBERRY.ts.net/v1/gafas/capturas \
  -H "Authorization: Bearer $CLAVE" -H "Content-Type: application/json" \
  -d '{"capture_id":"<UUID nuevo>","mode":"preguntar","question":"¿Qué planta es?","photo":"<JPEG en base64>"}'
```

`mode` es `describir`, `leer` o `preguntar` (el único que lleva `question`). La
respuesta siempre trae `status` y `text`, también cuando algo falla. Cuando sale
bien trae además `mood`, el ánimo de Shoko: `{"mode": "entusiasmo", "level": 1}`.
Con `"follow_up": true` en la petición, Shoko puede terminar con una pregunta de sí
o no, que llega aparte en `follow_up`; el «sí» se manda como otra captura con la misma
foto. Reintentar con el mismo `capture_id` o `message_id` devuelve la misma respuesta sin volver a
cobrarla.

`/v1/gafas/preguntas` contesta sobre lo que ya se vio, sin foto nueva: recibe
`question_id`, `question` y `memories`, una lista de `{"when", "text"}` de lo más nuevo
a lo más viejo. Si la respuesta sale de una de ellas, `memory` dice cuál, contando desde
0. Una captura en modo `preguntar` también puede llevar `memories`.

**Con otro proveedor** (por ejemplo, un adaptador de Anthropic): basta con que
declare `supports_images = True` y convierta `ChatMessage.images` al formato de
su API. Son textos en base64; `image_media_type` (en `llm/models.py`) dice si
cada uno es JPEG o PNG.

## Freno de gastos

Un solo tope para todo lo que cobra: el modelo de lenguaje y la voz de Fish Audio. Se
pone en `.env`, en pesos, y se cambia reiniciando Shoko:

```bash
ASUNA_BUDGET__MONTHLY_LIMIT_MXN=2000   # unos 100 USD
```

- **Al llegar se detiene sola.** No sale ninguna llamada más, ni del modelo ni de la voz,
  hasta el día 1. Lo que no usa la nube (recordatorios, notas guardadas) sigue igual.
- **Avisa antes**, una vez, al pasar del 80 % (`ASUNA_BUDGET__WARN_RATIO`).
- **No se queda muda:** explica por qué dejó de contestar y cuándo vuelve. Los textos son
  fijos y están en `core/limit_notices.py`, para llevarlos ya grabados donde hable.
- **Un error no se acaba el mes en un día:** hay un tope diario, la décima parte del
  mensual si no pones `ASUNA_BUDGET__DAILY_LIMIT_MXN`.
- `asuna gastos` enseña cuánto va y cuánto fue de voz.

La voz se cuenta antes de enviarla, así que nunca pasa del tope. Lo que cuesta una
respuesta del modelo no se sabe hasta que termina: la última puede pasarse por lo que
cueste ella sola, normalmente centavos. Una llamada cortada a medias se cuenta de más, porque el
proveedor puede cobrarla.

Cada instalación cuenta solo lo suyo, y la voz que la app del iPhone pide con su propia
clave no pasa por aquí. Por eso conviene poner también un tope en cada proveedor, que
vale para todos los equipos a la vez:

- El modelo: el límite de gasto de tu cuenta, con la recarga automática apagada. En
  Claude está [aquí](https://platform.claude.com/spending/spend-limits).
- Fish Audio: el límite de gasto de la clave, al crearla o editarla.

Las tarifas están en `config/defaults.yaml`, con su fuente y su fecha. Si un proveedor
cambia de precio, se corrige ahí. Un modelo sin tarifa no se usa.

## Con qué modelo contesta

De fábrica, todo va con `ASUNA_LLM__MODEL`. Con otro para lo difícil, Shoko escoge sola:

```bash
ASUNA_LLM__MODEL=claude-haiku-5-5
ASUNA_LLM__HARD_MODEL=claude-sonnet-5-6
ASUNA_LLM__BEST_MODEL=claude-opus-5-6   # opcional
```

| Escalón | Cuándo | Espacio para contestar |
|---|---|---|
| El de siempre | Casi todo | 1,024 tokens |
| Difícil | Resolver, demostrar, comparar, analizar, un ensayo, un plan, código, una foto, un PDF, algo muy largo | 4,096 |
| El mejor | «Con el mejor modelo…», o «piénsalo mejor» después de algo difícil | 8,192 |

- Lo decide el código con lo que dice la pregunta (`llm/routing.py`), sin preguntarle a
  otro modelo. Ante la duda, el de siempre; «piénsalo mejor» sube uno.
- «¿Y la b?» sigue con el modelo de la a.
- Pasado el 80 % del tope, todo baja un escalón.
- Cada modelo necesita su tarifa: sin ella, Shoko no arranca.

Un adaptador propio tiene que usar `request.model` y `request.reasoning_effort`, y decir
en `efforts_for` qué niveles acepta cada modelo. En Claude, lo que piensa antes de
contestar sale de `max_tokens`. Para que su caché sirva, el corte va al final de la
Persona: lo que sigue en `system` cambia con el estado de ánimo.

## Estructura

| Ruta | Contenido |
|---|---|
| `src/asuna/` | Paquete Python |
| `tests/` | Pruebas (algunas dependen de archivos omitidos y pueden fallar) |
| `packaging/` | Empaquetado para Windows |
