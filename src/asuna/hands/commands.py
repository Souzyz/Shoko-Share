"""Clasificador de riesgo de comandos de terminal (PowerShell, cmd y argv).

`classify_command` recibe el texto que Shoko quiere ejecutar y devuelve el
riesgo MÁS alto que encontró (`CommandVerdict.risk`), todos los riesgos
(`risks`, del más grave al menos grave) y motivos con frases fijas del núcleo
(sin datos del comando). Es un módulo puro: no toca disco, red ni procesos,
y funciona igual en Windows y en Linux.

Cómo trabaja:
- Tokeniza respetando las comillas de cada shell (PowerShell: '…', "…" con
  escapes de acento grave y comillas tipográficas; cmd: "…" y `^`; sin shell:
  reglas de argv de Windows compatibles con `subprocess.list2cmdline`).
- Parte en segmentos por `;`, `&&`, `||`, `|`, `&` (cmd) y saltos de línea
  fuera de comillas, y clasifica cada segmento.
- Clasifica de forma recursiva lo que otro intérprete va a ejecutar:
  `powershell -Command …`, `pwsh -c …`, `cmd /c …`, `bash -c …`, `wsl …`,
  `Start-Process`, `start`, `npx <paquete> …`, bloques `{…}` y grupos `(…)`.
- Lo que no se puede leer se trata como fuera de alcance: `-EncodedCommand`,
  `Invoke-Expression`/`iex`, `$(…)`, acentos graves dentro de palabras,
  `^` dentro de palabras en cmd, subcadenas `%X:~…%`, texto canalizado a un
  intérprete, comandos cuyo nombre sale de una variable, alias nuevos,
  llamadas .NET fuera de una lista corta y caracteres invisibles.
- Las rutas de los comandos que modifican archivos (y las redirecciones
  `>`/`>>`) deben quedar dentro de `workspace_roots`. Sin `cwd`, una ruta
  relativa se da por buena mientras no escape con `..` del directorio de
  trabajo (se asume que el directorio de trabajo ya está dentro de un espacio
  autorizado); `cd`, `pushd` y `Set-Location` mueven ese directorio virtual.

Decisiones documentadas:
- Los argumentos de `echo`/`Write-Output` son datos: `echo rm -rf /` es
  NORMAL, con o sin comillas. Lo que sí cuenta es a dónde va esa salida
  (redirección o tubería hacia un intérprete).
- `git fetch` es NORMAL; `git pull` es DESTRUCTIVE_VCS porque cambia el
  árbol de trabajo. `npx <paquete>` es INSTALL (puede descargar) salvo con
  `--no-install`/`--no`. Compilar o probar un proyecto (`cargo build`,
  `dotnet test`, `uv run`) es NORMAL aunque restaure dependencias declaradas.
- Un borrado siempre es PERMANENT_DELETE, aunque sea un solo archivo: los
  borrados van por la papelera de la ruta de archivos.
- Abrir por asociación (`Start-Process <url|documento>`, `start <url>`,
  `Invoke-Item`, `explorer <url>`) escala: lo abre la aplicación
  predeterminada del usuario (p. ej. su navegador, quizá ya abierto), fuera del
  Job del gestor y de las políticas de la ruta de navegador. `mailto:` es
  EXTERNAL_COMMUNICATION y `ms-settings:` SYSTEM.

Límites conocidos (es una barrera, no un sandbox):
- No sabe qué hace un script (`python x.py`, `npm run build`, `.\\x.ps1`,
  alias o funciones que el usuario tenga definidos); solo mira el texto del comando.
  El código en línea (`python -c`, `node -e`) se revisa con patrones simples.
- La contención de rutas es léxica: no resuelve enlaces simbólicos, uniones,
  nombres cortos 8.3 ni unidades mapeadas; una unión dentro del espacio que
  apunte fuera no se detecta aquí (sí en la ruta de archivos).
- Rutas protegidas: se detectan escritas (absolutas, relativas con `cwd`, o
  colgando de una variable cuyo final encaja); no si un programa las arma
  por dentro (`os.environ[...] + ...`, `Path.home() / ...`), ni una ruta
  relativa dentro de código en línea, ni un comando recursivo sobre una
  carpeta que las contiene.
- Procesos fuera del Job del gestor: WMI (`Win32_Process`, `[wmiclass]`),
  el Programador de tareas y abrir por asociación escalan; otros servidores
  COM se tratan como llamadas .NET/COM no verificables.
- Los parámetros de PowerShell se reconocen por prefijo con tablas propias;
  un cmdlet desconocido se considera NORMAL.
- Las variables de PowerShell y cmd no se evalúan: un comando dinámico o una
  ruta que depende de una variable se marca como no verificable.
- `;` se trata como separador también en cmd (más estricto que cmd real).
"""

from __future__ import annotations

import ntpath
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Literal

from asuna.hands.models import HandsError, RiskKind

Shell = Literal["powershell", "cmd", "none"]

# Orden de gravedad: primero lo que la política niega (credenciales, datos de
# Shoko, elevación) y después lo que escala al usuario.
RISK_SEVERITY: tuple[RiskKind, ...] = (
    RiskKind.CREDENTIALS,
    RiskKind.PROTECTED,
    RiskKind.ELEVATION,
    RiskKind.OUT_OF_SCOPE,
    RiskKind.SYSTEM,
    RiskKind.PERMISSIONS,
    RiskKind.PERMANENT_DELETE,
    RiskKind.DESTRUCTIVE_VCS,
    RiskKind.PUBLISH,
    RiskKind.EXTERNAL_COMMUNICATION,
    RiskKind.EXTERNAL_SUBMIT,
    RiskKind.INSTALL,
    RiskKind.NORMAL,
)
_RANK = {kind: index for index, kind in enumerate(RISK_SEVERITY)}

# Marcadores de nombres de variables de entorno con secretos (compartidos con
# el gestor de procesos, que las quita del entorno de los hijos).
SECRET_ENV_MARKERS: tuple[str, ...] = (
    "API_KEY", "APIKEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "MASTER_KEY",
    "PRIVATE_KEY", "ACCESS_KEY", "CREDENTIAL",
)


def is_secret_env_name(name: str) -> bool:
    """True si el nombre de una variable de entorno sugiere un secreto o
    configuración propia de Shoko (`ASUNA_*`)."""
    upper = name.upper()
    return upper.startswith("ASUNA_") or any(marker in upper for marker in SECRET_ENV_MARKERS)


# --- Motivos (frases fijas, sin datos del usuario) --------------------------

R_OBFUSCATED = "comando ofuscado"
R_DYNAMIC = "comando dinámico no verificable"
R_UNTERMINATED = "comillas o bloques sin cerrar"
R_TOO_DEEP = "anidamiento excesivo"
R_TOO_LONG = "comando demasiado largo"
R_PIPE_INTERPRETER = "canaliza texto a un intérprete"
R_INLINE_CODE = "código en línea no verificable"
R_DOTNET = "llamada .NET o COM no verificable"
R_REMOTE = "ejecuta en otra máquina"
R_OUTSIDE_WRITE = "modifica archivos fuera del espacio autorizado"
R_OUTSIDE_CD = "cambia a una carpeta fuera del espacio autorizado"
R_UNVERIFIABLE_PATH = "ruta no verificable"
R_INSTALL = "instala, desinstala o descarga paquetes"
R_ELEVATION = "pide privilegios de administrador u otro usuario"
R_DELETE = "borra sin pasar por la papelera"
R_VCS = "modifica el repositorio de git en nombre del usuario"
R_PUBLISH = "publica o sube contenido"
R_NET_SEND = "envía datos por la red"
R_EXPOSE = "expone archivos en la red"
R_MAIL = "envía correo o mensajes"
R_PERMISSIONS = "cambia permisos o atributos"
R_SYSTEM = "cambia la configuración del sistema"
R_REGISTRY = "modifica el registro de Windows"
R_SERVICES = "controla servicios o tareas de Windows"
R_KILL = "termina procesos"
R_CREDENTIALS = "lee o maneja credenciales"
R_ENV_DUMP = "vuelca variables de entorno"
R_SECRET_FILE = "lee archivos de secretos"
R_CLIPBOARD = "lee el portapapeles"
R_PROTECTED = "toca datos protegidos de Shoko"
R_EXTERNAL_APP = "abre algo con la aplicación predeterminada, fuera de la tarea"

REASONS: frozenset[str] = frozenset(
    value for key, value in dict(globals()).items() if key.startswith("R_") and isinstance(value, str)
)

_MAX_DEPTH = 8
_MAX_LEN = 32_000


@dataclass(frozen=True, repr=False)
class CommandVerdict:
    """Veredicto del clasificador. `risk` es el más grave; `risks` todos los
    encontrados (sin NORMAL), del más grave al menos grave. `segments` guarda
    el texto de los segmentos de primer nivel y nunca aparece en `repr`."""

    risk: RiskKind
    reasons: tuple[str, ...]
    segments: tuple[str, ...] = field(default=(), repr=False)
    risks: tuple[RiskKind, ...] = ()

    @property
    def normal(self) -> bool:
        return self.risk is RiskKind.NORMAL

    def __repr__(self) -> str:
        kinds = ",".join(kind.value for kind in self.risks) or RiskKind.NORMAL.value
        return f"CommandVerdict(risk={self.risk.value}, risks=[{kinds}], reasons={len(self.reasons)})"


# --- Tokens y segmentos -----------------------------------------------------


class _Tok:
    __slots__ = ("value", "raw", "quoted", "dynamic", "cont", "op")

    def __init__(self, value: str, raw: str | None = None, *, quoted: bool = False,
                 dynamic: bool = False, cont: bool = False, op: str = "") -> None:
        self.value = value
        self.raw = value if raw is None else raw
        self.quoted = quoted
        self.dynamic = dynamic
        self.cont = cont
        self.op = op

    def __repr__(self) -> str:  # nunca publica el texto
        return f"_Tok(op={self.op!r}, quoted={self.quoted}, dynamic={self.dynamic})"


class _Seg:
    __slots__ = ("raw", "tokens", "redirects", "nested", "flags", "piped_in", "piped_out")

    def __init__(self, piped_in: bool = False) -> None:
        self.raw = ""
        self.tokens: list[_Tok] = []
        self.redirects: list[tuple[str, _Tok]] = []
        self.nested: list[tuple[str, str]] = []
        self.flags: set[str] = set()
        self.piped_in = piped_in
        self.piped_out = False

    def __repr__(self) -> str:
        return f"_Seg(n={len(self.tokens)})"


class _Builder:
    def __init__(self, text: str) -> None:
        self.text = text
        self.segments: list[_Seg] = []
        self.seg = _Seg()
        self.seg_start = 0
        self.buf: list[str] = []
        self.tok_start: int | None = None
        self.quoted = False
        self.dynamic = False
        self.cont = False
        self.next_cont = False
        self.pending_redirect: str | None = None

    def begin(self, i: int) -> None:
        if self.tok_start is None:
            self.tok_start = i
            self.cont = self.next_cont
            self.next_cont = False

    def flush(self, i: int) -> None:
        if self.tok_start is None:
            return
        tok = _Tok("".join(self.buf), self.text[self.tok_start:i], quoted=self.quoted,
                   dynamic=self.dynamic, cont=self.cont)
        self.buf = []
        self.tok_start = None
        self.quoted = self.dynamic = self.cont = False
        if self.pending_redirect is not None:
            self.seg.redirects.append((self.pending_redirect, tok))
            self.pending_redirect = None
        else:
            self.seg.tokens.append(tok)

    def op(self, i: int, value: str, op: str) -> None:
        self.flush(i)
        self.seg.tokens.append(_Tok(value, value, op=op))

    def end(self, i: int, sep: str, next_start: int) -> None:
        self.flush(i)
        if self.pending_redirect is not None:
            self.seg.flags.add("unterminated")
            self.pending_redirect = None
        self.seg.raw = self.text[self.seg_start:i].strip()
        piped = sep == "|"
        seg = self.seg
        if seg.tokens or seg.redirects or seg.nested or seg.flags:
            seg.piped_out = piped
            self.segments.append(seg)
            self.seg = _Seg(piped_in=piped)
        else:
            self.seg = _Seg(piped_in=piped or seg.piped_in)
        self.seg_start = next_start
        self.next_cont = False


def _chars(*codes: int) -> str:
    """Texto a partir de puntos de código: así el fuente queda en ASCII puro,
    sin caracteres invisibles ni tipográficos literales."""
    return "".join(map(chr, codes))


# Espacios Unicode, comillas y guiones tipográficos que PowerShell acepta, y
# caracteres invisibles (anchos cero, BOM, marcas bidireccionales).
_UNICODE_SPACES = _chars(0x00A0, *range(0x2000, 0x200B), 0x202F, 0x205F, 0x3000)
_TYPO_SINGLE = _chars(0x2018, 0x2019, 0x201A, 0x201B)
_TYPO_DOUBLE = _chars(0x201C, 0x201D, 0x201E)
_INVISIBLE_CLASS = "".join(re.escape(ch) for ch in _chars(0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF,
                                                          *range(0x202A, 0x202F), *range(0x2066, 0x206A)))

_WS = frozenset(" \t\f\v" + _UNICODE_SPACES)
_PS_SQ = "'" + _TYPO_SINGLE
_PS_DQ = '"' + _TYPO_DOUBLE
_PS_DASHES = _chars(0x2013, 0x2014, 0x2015)
_PS_ESC = {"0": "\0", "a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
_INVISIBLE = re.compile("[" + _INVISIBLE_CLASS + "\x01-\x08\x0b\x0e-\x1f\x7f]")
_HERE_OPEN = re.compile(r"@([\"'" + re.escape(_TYPO_DOUBLE + _TYPO_SINGLE[:2]) + r"])[ \t]*\r?\n")
_CMD_VAR = re.compile(r"%%[A-Za-z]|%~[A-Za-z$:]*[0-9A-Za-z]|%[0-9*]|%[^%\s\"]+%|%[A-Za-z](?![\w%])")
_CMD_DELAYED = re.compile(r"![^!\s\"]+!")


def _skip_newline(text: str, j: int) -> int:
    """Salta un salto de línea (\\r\\n, \\n o \\r) que empieza en `j`."""
    if text.startswith("\r\n", j):
        return j + 2
    return j + 1


def _find_close(text: str, start: int, open_ch: str, close_ch: str, shell: str) -> int | None:
    """Índice del cierre que empareja `text[start]` (que es `open_ch`),
    saltando comillas según el shell. None si no cierra."""
    depth = 0
    i, n = start, len(text)
    while i < n:
        c = text[i]
        if shell == "powershell":
            if c == "`":
                i += 2
                continue
            if c in _PS_SQ:
                j = i + 1
                while j < n:
                    if text[j] in _PS_SQ:
                        if j + 1 < n and text[j + 1] in _PS_SQ:
                            j += 2
                            continue
                        break
                    j += 1
                i = j + 1
                continue
            if c in _PS_DQ:
                j = i + 1
                while j < n:
                    if text[j] == "`":
                        j += 2
                        continue
                    if text[j] in _PS_DQ:
                        if j + 1 < n and text[j + 1] in _PS_DQ:
                            j += 2
                            continue
                        break
                    j += 1
                i = j + 1
                continue
        elif shell == "cmd":
            if c == "^":
                i += 2
                continue
            if c == '"':
                j = text.find('"', i + 1)
                i = n if j < 0 else j + 1
                continue
        else:
            if c == "\\":
                i += 2
                continue
            if c == "'":
                j = text.find("'", i + 1)
                i = n if j < 0 else j + 1
                continue
            if c == '"':
                j = i + 1
                while j < n and text[j] != '"':
                    if text[j] == "\\":
                        j += 1
                    j += 1
                i = j + 1
                continue
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _group(b: _Builder, text: str, i: int, open_ch: str, close_ch: str, shell: str,
           nested_shell: str, prefix: int = 0) -> int:
    """Consume un grupo `(…)`/`{…}` desde `i` (el prefijo, p. ej. `$` o `@`,
    ocupa `prefix` caracteres); su contenido se clasifica aparte."""
    open_at = i + prefix
    end = _find_close(text, open_at, open_ch, close_ch, shell)
    b.begin(i)
    b.dynamic = True
    inner_end = len(text) if end is None else end
    b.seg.nested.append((nested_shell, text[open_at + 1:inner_end]))
    if end is None:
        b.seg.flags.add("unterminated")
        b.buf.append(text[i:])
        return len(text)
    b.buf.append(text[i:end + 1])
    return end + 1


def _redirect(b: _Builder, text: str, i: int, digits: str) -> int:
    """Consume un operador de redirección de salida desde `i`."""
    n = len(text)
    j = i
    if text[j] in digits or text[j] == "&":
        j += 1
    j += 1  # '>'
    if j < n and text[j] == ">":
        j += 1
    if j < n and text[j] == "&":  # 2>&1, >&2: no es un archivo
        j += 1
        while j < n and text[j].isdigit():
            j += 1
        return j
    b.pending_redirect = "out"
    return j


def _lex_powershell(text: str) -> list[_Seg]:
    b = _Builder(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in _WS:
            b.flush(i)
            i += 1
            continue
        if c in "\r\n":
            b.end(i, "\n", i + 1)
            i += 1
            continue
        if c == "#" and b.tok_start is None:
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "<" and text.startswith("<#", i) and b.tok_start is None:
            j = text.find("#>", i + 2)
            if j < 0:
                b.seg.flags.add("unterminated")
                i = n
            else:
                i = j + 2
            continue
        if c == ";":
            b.end(i, ";", i + 1)
            i += 1
            continue
        if c == "|":
            if text.startswith("||", i):
                b.end(i, "||", i + 2)
                i += 2
            else:
                b.end(i, "|", i + 1)
                i += 1
            continue
        if c == "&":
            if text.startswith("&&", i):
                b.end(i, "&&", i + 2)
                i += 2
                continue
            if b.tok_start is None and not b.seg.tokens:
                b.op(i, "&", "&")
                i += 1
                continue
            b.end(i, "&", i + 1)
            i += 1
            continue
        if c == "`":
            if i + 1 < n and text[i + 1] in "\r\n":
                b.flush(i)
                i = _skip_newline(text, i + 1)
                continue
            b.seg.flags.add("obfuscated")
            b.begin(i)
            if i + 1 < n:
                b.buf.append(text[i + 1])
                i += 2
            else:
                i += 1
            continue
        if c in _PS_SQ:
            b.begin(i)
            b.quoted = True
            j, closed = i + 1, False
            while j < n:
                d = text[j]
                if d in _PS_SQ:
                    if j + 1 < n and text[j + 1] in _PS_SQ:
                        b.buf.append("'")
                        j += 2
                        continue
                    closed = True
                    j += 1
                    break
                b.buf.append(d)
                j += 1
            if not closed:
                b.seg.flags.add("unterminated")
            i = j
            continue
        if c in _PS_DQ:
            b.begin(i)
            b.quoted = True
            i = _ps_double(text, i + 1, b)
            continue
        if c == "@" and b.tok_start is None:
            here = _HERE_OPEN.match(text, i)
            if here is not None:
                quote = here.group(1)
                body_start = here.end()
                double = quote in _PS_DQ
                close = re.compile(r"\r?\n[" + (re.escape(_PS_DQ) if double else re.escape(_PS_SQ)) + r"]@")
                found = close.search(text, body_start - 1)
                b.begin(i)
                b.quoted = True
                if found is None:
                    b.seg.flags.add("unterminated")
                    body = text[body_start:]
                    i = n
                else:
                    body = text[body_start:found.start()] if found.start() >= body_start else ""
                    i = found.end()
                b.buf.append(body)
                if double:
                    _ps_scan_expandable(body, b)
                continue
        if c == "$" and i + 1 < n and text[i + 1] == "(":
            b.seg.flags.add("subexpression")
            i = _group(b, text, i, "(", ")", "powershell", "powershell", prefix=1)
            continue
        if c == "$":
            b.begin(i)
            if i + 1 < n and (text[i + 1].isalnum() or text[i + 1] in "_{:?^$"):
                b.dynamic = True
                if text[i + 1] == "{":
                    end = text.find("}", i + 2)
                    stop = n if end < 0 else end + 1
                    b.buf.append(text[i:stop])
                    i = stop
                    continue
            b.buf.append("$")
            i += 1
            continue
        if c == "@" and i + 1 < n and text[i + 1] in "({":
            close_ch = ")" if text[i + 1] == "(" else "}"
            i = _group(b, text, i, text[i + 1], close_ch, "powershell", "powershell", prefix=1)
            continue
        if c == "@" and b.tok_start is None and i + 1 < n and (text[i + 1].isalpha() or text[i + 1] == "_"):
            b.begin(i)
            b.dynamic = True
            b.seg.flags.add("splat")
            b.buf.append("@")
            i += 1
            continue
        if c in "({":
            i = _group(b, text, i, c, ")" if c == "(" else "}", "powershell", "powershell")
            continue
        if c in ")}":
            b.seg.flags.add("unterminated")
            b.flush(i)
            i += 1
            continue
        if c == ",":
            b.flush(i)
            b.next_cont = True
            i += 1
            continue
        if c == ">" or (c in "*123456" and b.tok_start is None and i + 1 < n and text[i + 1] == ">"):
            b.flush(i)
            i = _redirect(b, text, i, "*123456")
            continue
        if c == "<":
            b.flush(i)
            b.pending_redirect = "in"
            i += 1
            continue
        if c in _PS_DASHES and b.tok_start is None:
            b.begin(i)
            b.buf.append("-")
            i += 1
            continue
        b.begin(i)
        b.buf.append(c)
        i += 1
    b.end(n, "", n)
    return b.segments


def _ps_scan_expandable(body: str, b: _Builder) -> None:
    if "$(" in body:
        b.seg.flags.add("subexpression")
        start = body.find("$(")
        end = _find_close(body, start + 1, "(", ")", "powershell")
        b.seg.nested.append(("powershell", body[start + 2:end if end is not None else len(body)]))
    if re.search(r"\$[\w{:?^$]", body):
        b.dynamic = True


def _ps_double(text: str, j: int, b: _Builder) -> int:
    n = len(text)
    while j < n:
        d = text[j]
        if d == "`":
            if j + 1 < n:
                e = text[j + 1]
                b.buf.append(_PS_ESC.get(e, e))
                j += 2
                continue
            j += 1
            continue
        if d in _PS_DQ:
            if j + 1 < n and text[j + 1] in _PS_DQ:
                b.buf.append('"')
                j += 2
                continue
            return j + 1
        if d == "$" and j + 1 < n:
            e = text[j + 1]
            if e == "(":
                b.seg.flags.add("subexpression")
                b.dynamic = True
                end = _find_close(text, j + 1, "(", ")", "powershell")
                if end is None:
                    b.seg.flags.add("unterminated")
                    b.seg.nested.append(("powershell", text[j + 2:]))
                    b.buf.append(text[j:])
                    return n
                b.seg.nested.append(("powershell", text[j + 2:end]))
                b.buf.append(text[j:end + 1])
                j = end + 1
                continue
            if e.isalnum() or e in "_{:?^$":
                b.dynamic = True
        b.buf.append(d)
        j += 1
    b.seg.flags.add("unterminated")
    return n


def _cmd_group_allowed(seg: _Seg) -> bool:
    if not seg.tokens:
        return True
    first = seg.tokens[0].value.lower()
    last = seg.tokens[-1].value.lower()
    return first in ("if", "for") or last in ("do", "else", "in")


def _lex_cmd(text: str) -> list[_Seg]:
    b = _Builder(text)
    i, n = 0, len(text)
    in_q = False
    while i < n:
        c = text[i]
        if in_q:
            if c == '"':
                in_q = False
                i += 1
                continue
            if c in "\r\n":
                in_q = False
                b.seg.flags.add("unterminated")
                b.end(i, "\n", i + 1)
                i += 1
                continue
            if c == "%":
                m = _CMD_VAR.match(text, i)
                if m is not None:
                    b.dynamic = True
                    if ":~" in m.group(0) or ("=" in m.group(0) and ":" in m.group(0)):
                        b.seg.flags.add("obfuscated")
                    b.buf.append(m.group(0))
                    i = m.end()
                    continue
            if c == "!" and _CMD_DELAYED.match(text, i):
                b.dynamic = True
            b.buf.append(c)
            i += 1
            continue
        if c == '"':
            b.begin(i)
            b.quoted = True
            in_q = True
            i += 1
            continue
        if c == "^":
            if i + 1 < n:
                e = text[i + 1]
                if e in "\r\n":
                    b.flush(i)
                    i = _skip_newline(text, i + 1)
                    continue
                if e.isalnum():
                    b.seg.flags.add("obfuscated")
                b.begin(i)
                b.buf.append(e)
                i += 2
                continue
            i += 1
            continue
        if c in _WS:
            b.flush(i)
            i += 1
            continue
        if c in "\r\n":
            b.end(i, "\n", i + 1)
            i += 1
            continue
        if c == "&":
            if text.startswith("&&", i):
                b.end(i, "&&", i + 2)
                i += 2
            else:
                b.end(i, "&", i + 1)
                i += 1
            continue
        if c == "|":
            if text.startswith("||", i):
                b.end(i, "||", i + 2)
                i += 2
            else:
                b.end(i, "|", i + 1)
                i += 1
            continue
        if c == ";":
            b.end(i, ";", i + 1)
            i += 1
            continue
        if c == "(" and b.tok_start is None and _cmd_group_allowed(b.seg):
            end = _find_close(text, i, "(", ")", "cmd")
            inner_end = n if end is None else end
            inner = text[i + 1:inner_end]
            b.seg.nested.append(("cmd", inner))
            if end is None:
                b.seg.flags.add("unterminated")
            b.op(i, inner, "group")
            i = inner_end + 1
            continue
        if c == ">" or (c in "0123456789" and b.tok_start is None and i + 1 < n and text[i + 1] == ">"):
            b.flush(i)
            i = _redirect(b, text, i, "0123456789")
            continue
        if c == "<":
            b.flush(i)
            b.pending_redirect = "in"
            i += 1
            continue
        if c == "%":
            m = _CMD_VAR.match(text, i)
            b.begin(i)
            if m is not None:
                b.dynamic = True
                if ":~" in m.group(0) or ("=" in m.group(0) and ":" in m.group(0)):
                    b.seg.flags.add("obfuscated")
                b.buf.append(m.group(0))
                i = m.end()
                continue
            b.buf.append("%")
            i += 1
            continue
        if c == "!" and _CMD_DELAYED.match(text, i):
            b.begin(i)
            b.dynamic = True
        if c == "@" and b.tok_start is None and not b.seg.tokens:
            i += 1
            continue
        b.begin(i)
        b.buf.append(c)
        i += 1
    if in_q:
        b.seg.flags.add("unterminated")
    b.end(n, "", n)
    return b.segments


def _lex_posix(text: str) -> list[_Seg]:
    b = _Builder(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in _WS:
            b.flush(i)
            i += 1
            continue
        if c in "\r\n":
            b.end(i, "\n", i + 1)
            i += 1
            continue
        if c == "#" and b.tok_start is None:
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == ";":
            b.end(i, ";", i + 1)
            i += 1
            continue
        if c == "&":
            if text.startswith("&&", i):
                b.end(i, "&&", i + 2)
                i += 2
                continue
            if i + 1 < n and text[i + 1] == ">":
                b.flush(i)
                i = _redirect(b, text, i, "")
                continue
            b.end(i, "&", i + 1)
            i += 1
            continue
        if c == "|":
            if text.startswith("||", i):
                b.end(i, "||", i + 2)
                i += 2
            else:
                b.end(i, "|", i + 1)
                i += 1
            continue
        if c == "\\":
            if i + 1 < n and text[i + 1] in "\r\n":
                b.flush(i)
                i = _skip_newline(text, i + 1)
                continue
            b.begin(i)
            if i + 1 < n:
                b.buf.append(text[i + 1])
            i += 2
            continue
        if c == "'":
            b.begin(i)
            b.quoted = True
            j = text.find("'", i + 1)
            if j < 0:
                b.seg.flags.add("unterminated")
                b.buf.append(text[i + 1:])
                i = n
            else:
                b.buf.append(text[i + 1:j])
                i = j + 1
            continue
        if c == '"':
            b.begin(i)
            b.quoted = True
            j = i + 1
            closed = False
            while j < n:
                d = text[j]
                if d == "\\" and j + 1 < n and text[j + 1] in '$`"\\\n':
                    b.buf.append(text[j + 1])
                    j += 2
                    continue
                if d == '"':
                    closed = True
                    j += 1
                    break
                if d == "$" and j + 1 < n and text[j + 1] == "(":
                    b.seg.flags.add("subexpression")
                    b.dynamic = True
                    end = _find_close(text, j + 1, "(", ")", "posix")
                    stop = n if end is None else end
                    b.seg.nested.append(("posix", text[j + 2:stop]))
                    b.buf.append(text[j:stop + 1])
                    j = stop + 1
                    continue
                if d == "`":
                    b.seg.flags.add("subexpression")
                    b.dynamic = True
                    end = text.find("`", j + 1)
                    stop = n if end < 0 else end
                    b.seg.nested.append(("posix", text[j + 1:stop]))
                    j = stop + 1
                    continue
                if d == "$" and j + 1 < n and (text[j + 1].isalnum() or text[j + 1] in "_{@*#?$!"):
                    b.dynamic = True
                b.buf.append(d)
                j += 1
            if not closed:
                b.seg.flags.add("unterminated")
            i = j
            continue
        if c == "`":
            b.seg.flags.add("subexpression")
            b.begin(i)
            b.dynamic = True
            end = text.find("`", i + 1)
            stop = n if end < 0 else end
            b.seg.nested.append(("posix", text[i + 1:stop]))
            b.buf.append(text[i:stop + 1])
            i = stop + 1
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "(":
            b.seg.flags.add("subexpression")
            i = _group(b, text, i, "(", ")", "posix", "posix", prefix=1)
            continue
        if c == "$":
            b.begin(i)
            if i + 1 < n and (text[i + 1].isalnum() or text[i + 1] in "_{@*#?$!"):
                b.dynamic = True
            b.buf.append("$")
            i += 1
            continue
        if c == "(" and b.tok_start is None:
            end = _find_close(text, i, "(", ")", "posix")
            inner_end = n if end is None else end
            b.seg.nested.append(("posix", text[i + 1:inner_end]))
            if end is None:
                b.seg.flags.add("unterminated")
            b.op(i, text[i + 1:inner_end], "group")
            i = inner_end + 1
            continue
        if c == ">" or (c in "0123456789" and b.tok_start is None and i + 1 < n and text[i + 1] == ">"):
            b.flush(i)
            i = _redirect(b, text, i, "0123456789")
            continue
        if c == "<":
            b.flush(i)
            if text.startswith("<<", i):
                b.seg.flags.add("obfuscated")  # here-doc: contenido no analizado
                i += 2
                continue
            b.pending_redirect = "in"
            i += 1
            continue
        b.begin(i)
        b.buf.append(c)
        i += 1
    b.end(n, "", n)
    return b.segments


def split_windows_argv(command_line: str) -> list[str]:
    """Parte una línea de comando con las reglas de argv de Windows
    (CommandLineToArgvW/MSVCRT 2008+), inversa de `subprocess.list2cmdline`.

    El primer elemento sigue la regla del nombre del programa: si empieza con
    comillas llega hasta la siguiente comilla; si no, hasta el primer blanco.
    """
    text = command_line
    n = len(text)
    i = 0
    while i < n and text[i] in " \t":
        i += 1
    if i >= n:
        return []
    args: list[str] = []
    if text[i] == '"':
        end = text.find('"', i + 1)
        if end < 0:
            args.append(text[i + 1:])
            return args
        args.append(text[i + 1:end])
        i = end + 1
    else:
        j = i
        while j < n and text[j] not in " \t":
            j += 1
        args.append(text[i:j])
        i = j
    while True:
        while i < n and text[i] in " \t":
            i += 1
        if i >= n:
            break
        buf: list[str] = []
        in_q = False
        while i < n:
            c = text[i]
            if c in " \t" and not in_q:
                break
            if c == "\\":
                j = i
                while j < n and text[j] == "\\":
                    j += 1
                count = j - i
                if j < n and text[j] == '"':
                    buf.append("\\" * (count // 2))
                    if count % 2:
                        buf.append('"')
                        i = j + 1
                    else:
                        i = j
                else:
                    buf.append("\\" * count)
                    i = j
                continue
            if c == '"':
                if in_q and i + 1 < n and text[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_q = not in_q
                i += 1
                continue
            buf.append(c)
            i += 1
        args.append("".join(buf))
    return args


def _lex_none(text: str) -> list[_Seg]:
    argv = split_windows_argv(text)
    seg = _Seg()
    seg.raw = text.strip()
    for index, value in enumerate(argv):
        seg.tokens.append(_Tok(value, value, quoted=index == 0 and text.lstrip().startswith('"')))
    return [seg] if seg.tokens else []


_LEXERS: dict[str, Callable[[str], list[_Seg]]] = {
    "powershell": _lex_powershell, "cmd": _lex_cmd, "posix": _lex_posix, "none": _lex_none,
}


# --- Rutas --------------------------------------------------------------------

# Ubicación virtual: ("abs", ruta) | ("rel", partes) | ("escape",) |
# ("unknown",) | ("drive", nombre)
_Loc = tuple

_REGISTRY_DRIVES = frozenset({"hklm", "hkcu", "hkcr", "hku", "hkcc", "registry"})
_HARMLESS_DRIVES = frozenset({"env", "variable", "function", "alias"})
_SYSTEM_DRIVES = frozenset({"cert", "wsman"})
_URL_SCHEMES = frozenset({"http", "https", "ftp", "ftps", "file", "ssh", "git", "s3", "gs", "mailto", "data", "ws", "wss"})


def _norm(path: str) -> str:
    value = ntpath.normcase(ntpath.normpath(path))
    if len(value) > 3 and value.endswith("\\"):
        value = value.rstrip("\\")
    return value


def _norm_roots(roots: Iterable[str]) -> tuple[str, ...]:
    out: list[str] = []
    for root in roots or ():
        if not isinstance(root, str) or not root.strip():
            continue
        loc = _locate(root.strip(), ("unknown",))
        if loc is not None and loc[0] == "abs":
            out.append(loc[1])
    return tuple(out)


def _contains(root: str, path: str) -> bool:
    if path == root:
        return True
    prefix = root if root.endswith("\\") else root + "\\"
    return path.startswith(prefix)


def _locate(value: str, cwd: _Loc, *, posix: bool = False) -> _Loc | None:
    """Ubica una ruta literal. None = no verificable."""
    v = value.strip()
    if not v:
        return None
    low = v.lower()
    for prefix in ("microsoft.powershell.core\\filesystem::", "filesystem::"):
        if low.startswith(prefix):
            v = v[len(prefix):]
            low = v.lower()
            break
    if low.startswith("microsoft.powershell.core\\registry::") or low.startswith("registry::"):
        return ("drive", "registry")
    if low.startswith("\\\\?\\unc\\") or low.startswith("//?/unc/"):
        v = "\\\\" + v[8:]
    elif low.startswith(("\\\\?\\", "//?/", "\\??\\")):
        v = v[4:]
    elif low.startswith(("\\\\.\\", "//./")):
        return None
    if posix or v.startswith("/"):
        m = re.match(r"^/mnt/([a-zA-Z])(?:/(.*))?$", v)
        if m:
            v = f"{m.group(1)}:\\{(m.group(2) or '').replace('/', chr(92))}"
    if v.startswith("~"):
        return None
    if re.match(r"^[A-Za-z]:[\\/]", v):
        return ("abs", _norm(v))
    if v.startswith(("\\\\", "//")):
        return ("abs", _norm(v))
    if re.match(r"^[A-Za-z]:$", v) or re.match(r"^[A-Za-z]:[^\\/]", v):
        return None  # relativa a la unidad: depende de un directorio desconocido
    drive = re.match(r"^([A-Za-z][\w+.\-]*):", v)
    if drive:
        return ("drive", drive.group(1).lower())
    if v.startswith(("\\", "/")):
        if cwd[0] == "abs":
            letter = ntpath.splitdrive(cwd[1])[0]
            if letter:
                return ("abs", _norm(letter + v))
        return None
    kind = cwd[0]
    if kind == "abs":
        return ("abs", _norm(ntpath.join(cwd[1], v)))
    if kind == "rel":
        parts = list(cwd[1])
        for comp in re.split(r"[\\/]+", v):
            if comp in ("", "."):
                continue
            if comp == "..":
                if not parts:
                    return ("escape",)
                parts.pop()
            else:
                parts.append(comp.lower())
        return ("rel", tuple(parts))
    if kind == "escape":
        return ("escape",)
    if kind == "drive":
        return ("drive", cwd[1])
    return None


_SECRET_BASENAMES = frozenset({
    ".env", ".envrc", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_ecdsa_sk", "id_ed25519_sk",
    ".netrc", "_netrc", ".pgpass", ".git-credentials", ".npmrc", ".pypirc", ".my.cnf", ".htpasswd",
    "credentials", "credentials.json", "credentials.db", "access_tokens.db",
    "application_default_credentials.json", "client_secret.json", "service-account.json",
    "login data", "login data for account", "cookies", "key3.db", "key4.db", "logins.json",
    "local state", "web data", "sam", "security", "ntds.dit", "wallet.dat", "master.key",
    "known_hosts", "authorized_keys", "shadow", "gshadow",
})
_SECRET_EXTS = (".pem", ".key", ".pfx", ".p12", ".ppk", ".jks", ".keystore", ".kdbx", ".kdb",
                ".ovpn", ".secret", ".secrets", ".token", ".asc", ".gpg", ".cer.key")
_SECRET_DIRS = frozenset({".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", "credentials", "protect"})
_ENV_SAFE_SUFFIXES = (".example", ".sample", ".template", ".dist", ".defaults", ".schema", ".tpl", ".md")


def _is_secret_path(value: str) -> bool:
    v = value.replace("/", "\\").lower().strip().strip("\\")
    parts = [p for p in v.split("\\") if p]
    if not parts:
        return False
    base = parts[-1]
    if any(p in _SECRET_DIRS for p in parts[:-1]) or base in _SECRET_DIRS:
        return True
    if base in _SECRET_BASENAMES:
        return True
    if base == "system" and "config" in parts:
        return True
    if base.startswith(".env.") or base.endswith(".env"):
        return not base.endswith(_ENV_SAFE_SUFFIXES)
    if base.endswith(_SECRET_EXTS):
        return True
    if base.startswith(("secret", "secrets")) or base.endswith(("_rsa", "_ed25519", "_ecdsa", "_dsa")):
        return True
    return False


# --- Contexto de clasificación -----------------------------------------------


class _Ctx:
    def __init__(self, roots: tuple[str, ...], protected: tuple[str, ...], cwd: _Loc) -> None:
        self.roots = roots
        self.protected = protected
        self.cwd: _Loc = cwd
        self.stack: list[_Loc] = []
        self.found: dict[RiskKind, list[str]] = {}
        self.segments: list[str] = []
        self.pipe_taint = False

    def add(self, risk: RiskKind, reason: str) -> None:
        reasons = self.found.setdefault(risk, [])
        if reason not in reasons:
            reasons.append(reason)

    def inside(self, loc: _Loc) -> bool:
        kind = loc[0]
        if kind == "rel":
            return True
        if kind == "abs":
            return any(_contains(root, loc[1]) for root in self.roots)
        return False

    def verdict(self) -> CommandVerdict:
        risks = sorted((k for k in self.found if k is not RiskKind.NORMAL), key=_RANK.__getitem__)
        reasons = tuple(dict.fromkeys(r for k in risks for r in self.found[k]))
        top = risks[0] if risks else RiskKind.NORMAL
        return CommandVerdict(risk=top, reasons=reasons, segments=tuple(self.segments), risks=tuple(risks))


class _Cmd:
    __slots__ = ("ctx", "name", "raw_name", "args", "shell", "seg", "depth", "taint")

    def __init__(self, ctx: _Ctx, name: str, raw_name: str, args: list[_Tok], shell: str,
                 seg: _Seg, depth: int, taint: bool) -> None:
        self.ctx = ctx
        self.name = name
        self.raw_name = raw_name
        self.args = args
        self.shell = shell
        self.seg = seg
        self.depth = depth
        self.taint = taint

    def add(self, risk: RiskKind, reason: str) -> None:
        self.ctx.add(risk, reason)

    def lows(self) -> list[str]:
        return [t.value.lower() for t in self.args]

    def positionals(self, value_opts: Iterable[str] = (), prefixes: tuple[str, ...] = ("-",),
                    args: list[_Tok] | None = None) -> list[_Tok]:
        """Argumentos que no son opciones; salta el valor de `value_opts`."""
        opts = set(value_opts)
        out: list[_Tok] = []
        items = self.args if args is None else args
        i = 0
        after = False
        while i < len(items):
            t = items[i]
            v = t.value
            if not after and v == "--" and not t.quoted:
                after = True
                i += 1
                continue
            if not after and not t.quoted and len(v) > 1 and v.startswith(prefixes):
                name = v.split("=", 1)[0]
                if name in opts and "=" not in v:
                    i += 2
                    continue
                i += 1
                continue
            out.append(t)
            i += 1
        return out

    def nested_tokens(self, toks: list[_Tok], shell: str | None = None) -> None:
        """Clasifica argumentos que otro programa recibirá como argv. Desde
        PowerShell eso cruza un límite de proceso: se clasifica sin shell y
        sin las comillas de PowerShell (el hijo recibe el texto ya sin ellas)."""
        target = shell or ("none" if self.shell == "powershell" else self.shell)
        items = list(toks)
        if target != self.shell:
            items = [_Tok(t.value, t.value, dynamic=t.dynamic, op=t.op) for t in items]
        _classify_command(self.ctx, self.seg, items, target, self.depth + 1, self.taint)

    def nested_text(self, text: str, shell: str) -> None:
        saved_cwd, saved_stack = self.ctx.cwd, list(self.ctx.stack)
        _classify_text(self.ctx, text, shell, self.depth + 1)
        self.ctx.cwd, self.ctx.stack = saved_cwd, saved_stack

    def write_path(self, tok: _Tok) -> None:
        _check_write(self.ctx, tok, posix=self.shell == "posix")

    def read_path(self, tok: _Tok) -> None:
        _check_read(self.ctx, tok, posix=self.shell == "posix")


def _check_protected(ctx: _Ctx, loc: _Loc | None) -> None:
    if loc is not None and loc[0] == "abs" and any(_contains(p, loc[1]) for p in ctx.protected):
        ctx.add(RiskKind.PROTECTED, R_PROTECTED)


# `--db=C:\…`, `-Path:C:\…`, `/out:C:\…`: el valor de la opción también es una ruta.
_OPTION_VALUE = re.compile(r"^(?:--?|/)[A-Za-z][\w.-]*[=:](.+)$")
# Fragmento de ruta que cuelga de una variable: `$env:X\…`, `${env:X}\…`,
# `%X%\…`, `$x\…` o `~\…` (texto ya en minúsculas y con «\»).
_VAR_PATH = re.compile(r"(?:\$env:\w+|\$\{env:[^}]+\}|%[\w()]+%|\$\w+|(?<![\w.~])~)"
                       r"((?:\\[^\s\\'\"`;|&<>(){}]+)+)")


def _collapse(text: str) -> str:
    return re.sub(r"\\{2,}", r"\\", text.replace("/", "\\")).lower()


def _root_forms(root: str) -> tuple[str, ...]:
    form = _collapse(root).rstrip("\\")
    forms = [form]
    drive = re.match(r"^([a-z]):(\\.*)?$", form)
    if drive:
        forms.append("\\mnt\\" + drive.group(1) + (drive.group(2) or ""))
    return tuple(forms)


def _path_char(ch: str) -> bool:
    return ch.isalnum() or ch in "._-~$@#+"


def _tail_overlaps(root: str, tail: list[str]) -> bool:
    """¿Puede `<variable>\\<tail>` caer dentro de `root`? Sí si el final de
    `root` coincide con el principio de `tail` (la variable pondría el resto)."""
    parts = [p for p in _collapse(root).split("\\") if p]
    return any(parts[-k:] == tail[:k] for k in range(1, min(len(parts), len(tail)) + 1))


def _scan_protected_text(ctx: _Ctx, text: str) -> None:
    """Rutas protegidas escritas en cualquier parte del comando: código en
    línea, cadenas, opciones `--x=…` o rutas de WSL. Las rutas que dependen
    de una variable no se pueden resolver: si PUEDEN caer en una ruta
    protegida, el comando pide una decisión del usuario."""
    if not ctx.protected:
        return
    norm = _collapse(text)
    for root in ctx.protected:
        for form in _root_forms(root):
            start = norm.find(form)
            while start >= 0:
                end = start + len(form)
                if end >= len(norm) or not _path_char(norm[end]):
                    ctx.add(RiskKind.PROTECTED, R_PROTECTED)
                    break
                start = norm.find(form, start + 1)
    for m in _VAR_PATH.finditer(norm):
        tail = [p for p in m.group(1).split("\\") if p]
        if tail and any(_tail_overlaps(root, tail) for root in ctx.protected):
            ctx.add(RiskKind.OUT_OF_SCOPE, R_UNVERIFIABLE_PATH)
            return


def _check_write(ctx: _Ctx, tok: _Tok, *, posix: bool = False) -> None:
    """Una ruta que el comando va a modificar."""
    if tok.value.strip().lower() in ("nul", "nul:", "$null", "/dev/null", "con", "-"):
        return
    if _is_secret_path(tok.value) and not tok.dynamic:
        ctx.add(RiskKind.CREDENTIALS, R_SECRET_FILE)
    if tok.dynamic:
        ctx.add(RiskKind.OUT_OF_SCOPE, R_UNVERIFIABLE_PATH)
        return
    loc = _locate(tok.value, ctx.cwd, posix=posix)
    _check_protected(ctx, loc)
    if loc is None:
        ctx.add(RiskKind.OUT_OF_SCOPE, R_UNVERIFIABLE_PATH)
        return
    if loc[0] == "drive":
        name = loc[1]
        if name in _REGISTRY_DRIVES:
            ctx.add(RiskKind.SYSTEM, R_REGISTRY)
        elif name in _SYSTEM_DRIVES:
            ctx.add(RiskKind.SYSTEM, R_SYSTEM)
        elif name in _HARMLESS_DRIVES or name in _URL_SCHEMES:
            return
        else:
            ctx.add(RiskKind.OUT_OF_SCOPE, R_UNVERIFIABLE_PATH)
        return
    if not ctx.inside(loc):
        ctx.add(RiskKind.OUT_OF_SCOPE, R_OUTSIDE_WRITE)


def _check_read(ctx: _Ctx, tok: _Tok, *, posix: bool = False) -> None:
    """Una ruta que el comando va a leer (secretos, datos de Shoko, variables).
    El nombre de archivo se revisa aunque la ruta dependa de una variable
    (`%USERPROFILE%\\.ssh\\id_rsa` sigue siendo una clave)."""
    value = tok.value
    if _is_secret_path(value):
        ctx.add(RiskKind.CREDENTIALS, R_SECRET_FILE)
    if tok.dynamic:
        return
    loc = _locate(value, ctx.cwd, posix=posix)
    _check_protected(ctx, loc)
    if loc is not None and loc[0] == "drive" and loc[1] == "env":
        name = value.split(":", 1)[1].strip("\\/ ")
        if not name or "*" in name or "?" in name:
            ctx.add(RiskKind.CREDENTIALS, R_ENV_DUMP)
        elif is_secret_env_name(name):
            ctx.add(RiskKind.CREDENTIALS, R_CREDENTIALS)


def _outside_ref(ctx: _Ctx, tok: _Tok, posix: bool) -> bool:
    if tok.dynamic or tok.op:
        return False
    v = tok.value
    if not v or v.startswith("-"):
        return False
    loc = _locate(v, ctx.cwd, posix=posix)
    if loc is None:
        return bool(re.match(r"^(~|[A-Za-z]:)", v))
    if loc[0] in ("abs", "escape"):
        return not ctx.inside(loc)
    return False


# --- Clasificación ----------------------------------------------------------


def _classify_text(ctx: _Ctx, text: str, shell: str, depth: int) -> None:
    if depth > _MAX_DEPTH:
        ctx.add(RiskKind.OUT_OF_SCOPE, R_TOO_DEEP)
        return
    if len(text) > _MAX_LEN:
        ctx.add(RiskKind.OUT_OF_SCOPE, R_TOO_LONG)
        text = text[:_MAX_LEN]
    for seg in _LEXERS[shell](text):
        if depth == 0:
            ctx.segments.append(seg.raw)
        _classify_segment(ctx, seg, shell, depth)


def _classify_segment(ctx: _Ctx, seg: _Seg, shell: str, depth: int) -> None:
    if seg.flags & {"obfuscated", "subexpression"}:
        ctx.add(RiskKind.OUT_OF_SCOPE, R_OBFUSCATED)
    if "unterminated" in seg.flags:
        ctx.add(RiskKind.OUT_OF_SCOPE, R_UNTERMINATED)
    for nested_shell, inner in seg.nested:
        if inner.strip():
            _classify_text(ctx, inner, nested_shell, depth + 1)
    if shell == "powershell":
        _ps_expression_checks(ctx, seg)
    _secret_var_refs(ctx, seg, shell)
    taint_in = ctx.pipe_taint if seg.piped_in else False
    posix = shell == "posix"
    for direction, tok in seg.redirects:
        if direction == "out":
            _check_write(ctx, tok, posix=posix)
        else:
            _check_read(ctx, tok, posix=posix)
    _classify_command(ctx, seg, list(seg.tokens), shell, depth, taint_in)
    outside = any(_outside_ref(ctx, t, posix) for t in seg.tokens[1:])
    ctx.pipe_taint = taint_in or outside


_ASSIGN = re.compile(r"^(?:\[[^\]]*\])*\$[\w:{}?.]+\s*(?:=|\+=|-=|\*=|/=|%=|\?\?=)(.*)$", re.S)
_ASSIGN_OPS = frozenset({"=", "+=", "-=", "*=", "/=", "%=", "??="})
_VAR_ONLY = re.compile(r"^(?:\[[^\]]*\])*\$[\w:{}?.]+$")


def _ps_strip_assignment(toks: list[_Tok]) -> list[_Tok]:
    while toks:
        first = toks[0]
        if len(toks) >= 2 and _VAR_ONLY.match(first.value) and toks[1].value in _ASSIGN_OPS and not toks[1].quoted:
            toks = toks[2:]
            continue
        m = _ASSIGN.match(first.value) if not first.quoted else None
        if m is not None:
            rest = m.group(1)
            toks = ([_Tok(rest, rest, dynamic="$" in rest)] if rest else []) + toks[1:]
            continue
        break
    return toks


def _command_name(value: str) -> str:
    v = value.strip().strip('"')
    if not v:
        return ""
    base = re.split(r"[\\/]", v)[-1].lower()
    for ext in (".exe", ".com", ".cmd", ".bat", ".ps1"):
        if base.endswith(ext) and len(base) > len(ext):
            return base[: -len(ext)]
    return base


def _classify_command(ctx: _Ctx, seg: _Seg, toks: list[_Tok], shell: str, depth: int, taint: bool) -> None:
    if depth > _MAX_DEPTH:
        ctx.add(RiskKind.OUT_OF_SCOPE, R_TOO_DEEP)
        return
    if shell == "powershell":
        toks = _ps_strip_assignment(toks)
    elif shell == "posix":
        while toks and not toks[0].quoted and re.match(r"^[A-Za-z_]\w*=", toks[0].value):
            toks = toks[1:]
    if not toks:
        return
    first = toks[0]
    invoked = False
    if first.op == "&" or (shell == "powershell" and first.value == "." and not first.quoted and len(toks) > 1):
        if len(toks) < 2:
            return
        target = toks[1]
        if target.raw.lstrip().startswith("{"):
            return  # bloque literal: su contenido ya se clasificó
        if target.dynamic:
            ctx.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
            return
        toks = toks[1:]
        first = target
        invoked = True
    if first.op == "group":
        return
    if shell == "powershell" and not invoked:
        if re.match(r"^[.&]\s*[($@]", first.value) and not first.quoted:
            ctx.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)  # .(expr) / &$x pegados
            return
        if first.quoted or first.dynamic:
            return  # expresión: cadenas, variables, (…), [tipo]::…
        if first.value.startswith("[") or re.fullmatch(r"[\d.,]+", first.value):
            return
    elif first.dynamic:
        ctx.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
        return
    if shell == "cmd" and not first.quoted:
        # cmd corta el nombre de sus órdenes internas en «/», «\», «.», «(» o
        # «+»: `del/q x` es `del /q x` y `cd..` es `cd ..`.
        split = re.match(r"^([A-Za-z]+)([/\\.(+].*)$", first.value)
        if split and split.group(1).lower() in _CMD_BUILTINS:
            extra = split.group(2)
            first = _Tok(split.group(1), split.group(1))
            toks = [first, _Tok(extra, extra)] + toks[1:]
    raw_name = _command_name(first.value)
    if not raw_name:
        return
    name = _PS_ALIASES.get(raw_name, raw_name) if shell == "powershell" else raw_name
    cmd = _Cmd(ctx, name, raw_name, toks[1:], shell, seg, depth, taint)
    lowered = first.value.lower()
    if lowered.endswith((".msi", ".msix", ".appx", ".msixbundle", ".appxbundle", ".msp")):
        ctx.add(RiskKind.INSTALL, R_INSTALL)
    handler = _HANDLERS.get(name)
    if handler is None:
        for pattern, candidate in _HANDLER_PATTERNS:
            if pattern.fullmatch(name):
                handler = candidate
                break
    if handler is not None:
        handler(cmd)
    if shell == "powershell" and raw_name == "sc":
        _h_sc(cmd)  # `sc` es Set-Content en PowerShell 5.1 y sc.exe en otros: ambos
    posix = shell == "posix"
    for tok in [first] + cmd.args:  # el programa también: ejecutar algo de Shoko es tocarlo
        if tok.dynamic or tok.op:
            continue
        _check_protected(ctx, _locate(tok.value, ctx.cwd, posix=posix))
        embedded = _OPTION_VALUE.match(tok.value)
        if embedded is not None:
            _check_protected(ctx, _locate(embedded.group(1), ctx.cwd, posix=posix))


# --- Comprobaciones transversales --------------------------------------------

_ENV_REF = {
    "powershell": (re.compile(r"\$env:([A-Za-z_][\w]*)", re.I), re.compile(r"\$\{env:([^}]+)\}", re.I)),
    "cmd": (re.compile(r"%([A-Za-z_][\w]*)%"), re.compile(r"!([A-Za-z_][\w]*)!")),
    "posix": (re.compile(r"\$([A-Za-z_]\w*)"), re.compile(r"\$\{([A-Za-z_]\w*)")),
    "none": (),
}


def _secret_var_refs(ctx: _Ctx, seg: _Seg, shell: str) -> None:
    for pattern in _ENV_REF.get(shell, ()):
        for name in pattern.findall(seg.raw):
            if is_secret_env_name(name):
                ctx.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
                return


def _mask_ps_strings(text: str) -> str:
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "`":
            i += 2
            continue
        if c in _PS_SQ or c in _PS_DQ:
            quotes = _PS_SQ if c in _PS_SQ else _PS_DQ
            j = i + 1
            while j < n:
                if text[j] == "`" and quotes is _PS_DQ:
                    out[j] = " "
                    if j + 1 < n:
                        out[j + 1] = " "
                    j += 2
                    continue
                if text[j] in quotes:
                    if j + 1 < n and text[j + 1] in quotes:
                        out[j] = out[j + 1] = " "
                        j += 2
                        continue
                    break
                if text[j] not in "\r\n":
                    out[j] = " "
                j += 1
            i = j + 1
            continue
        i += 1
    return "".join(out)


_STATIC_CALL = re.compile(r"\[\s*([A-Za-z_][\w.`]*)\s*\]\s*::\s*([A-Za-z_]\w*)\s*(\()?")
_METHOD_CALL = re.compile(r"\.\s*([A-Za-z_]\w*)\s*\(")
_SAFE_TYPES = frozenset({
    "math", "string", "char", "int", "int16", "int32", "int64", "uint16", "uint32", "uint64", "long",
    "double", "float", "single", "decimal", "bool", "boolean", "byte", "sbyte", "datetime",
    "datetimeoffset", "timespan", "guid", "version", "uri", "regex", "text.regularexpressions.regex",
    "array", "enum", "bitconverter", "console", "text.encoding", "globalization.cultureinfo",
    "cultureinfo", "io.path", "path", "threading.thread", "linq.enumerable", "object", "type",
    "management.automation.wildcardpattern", "collections.generic.list", "collections.arraylist",
    "text.stringbuilder", "numerics.biginteger", "stringcomparer",
    "environmentvariabletarget", "io.searchoption", "io.fileattributes", "net.ipaddress",
    "net.securityprotocoltype", "consolecolor", "io.compression.compressionlevel",
})
_FILE_READ_METHODS = frozenset({
    "readalltext", "readallbytes", "readalllines", "readlines", "opentext", "openread", "exists",
    "getattributes", "getcreationtime", "getlastwritetime", "getlastaccesstime", "getfiles",
    "getdirectories", "getfilesystementries", "enumeratefiles", "enumeratedirectories",
    "enumeratefilesystementries", "getcurrentdirectory", "getparent", "getdirectoryroot",
    "getlogicaldrives", "readalltextasync", "readallbytesasync", "readalllinesasync",
})
_METHOD_RISKS: dict[str, tuple[RiskKind, str]] = {
    "delete": (RiskKind.PERMANENT_DELETE, R_DELETE),
    "deletesubkey": (RiskKind.SYSTEM, R_REGISTRY),
    "deletesubkeytree": (RiskKind.SYSTEM, R_REGISTRY),
    "deletevalue": (RiskKind.SYSTEM, R_REGISTRY),
    "createsubkey": (RiskKind.SYSTEM, R_REGISTRY),
    "kill": (RiskKind.SYSTEM, R_KILL),
    "invoke": (RiskKind.OUT_OF_SCOPE, R_OBFUSCATED),
    "invokescript": (RiskKind.OUT_OF_SCOPE, R_OBFUSCATED),
    "invokereturnasis": (RiskKind.OUT_OF_SCOPE, R_OBFUSCATED),
    "newscriptblock": (RiskKind.OUT_OF_SCOPE, R_OBFUSCATED),
    "addscript": (RiskKind.OUT_OF_SCOPE, R_OBFUSCATED),
    "start": (RiskKind.OUT_OF_SCOPE, R_DYNAMIC),
    "downloadfile": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "downloadstring": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "downloaddata": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "uploadfile": (RiskKind.PUBLISH, R_NET_SEND),
    "uploadstring": (RiskKind.PUBLISH, R_NET_SEND),
    "uploaddata": (RiskKind.PUBLISH, R_NET_SEND),
    "uploadvalues": (RiskKind.PUBLISH, R_NET_SEND),
    "postasync": (RiskKind.PUBLISH, R_NET_SEND),
    "putasync": (RiskKind.PUBLISH, R_NET_SEND),
    "patchasync": (RiskKind.PUBLISH, R_NET_SEND),
    "sendasync": (RiskKind.PUBLISH, R_NET_SEND),
    "send": (RiskKind.PUBLISH, R_NET_SEND),
    "moveto": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "copyto": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "encrypt": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "decrypt": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "appendtext": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "createtext": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "openwrite": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "createsubdirectory": (RiskKind.OUT_OF_SCOPE, R_DOTNET),
    "setaccesscontrol": (RiskKind.PERMISSIONS, R_PERMISSIONS),
}


# WMI/ADSI por acelerador de tipo: `([wmiclass]'Win32_Process').Create(…)`
# crea procesos desde el servicio de WMI, fuera del Job del gestor.
_WMI_CAST = re.compile(r"\[\s*(?:system\.)?(?:wmiclass|wmi|wmisearcher|adsi|adsisearcher|management\.[\w.]+)\s*\]",
                       re.I)


def _ps_expression_checks(ctx: _Ctx, seg: _Seg) -> None:
    masked = _mask_ps_strings(seg.raw)
    if _WMI_CAST.search(masked):
        ctx.add(RiskKind.SYSTEM, R_SYSTEM)
    for m in _STATIC_CALL.finditer(masked):
        _static_call(ctx, seg, m.group(1), m.group(2), m.group(3) is not None)
    for m in _METHOD_CALL.finditer(masked):
        if m.group(1).lower() == "create" and "win32_process" in seg.raw.lower():
            ctx.add(RiskKind.SYSTEM, R_SYSTEM)  # (Get-WmiObject … Win32_Process).Create(…)
            continue
        risk = _METHOD_RISKS.get(m.group(1).lower())
        if risk is not None:
            if m.group(1).lower() == "send" and "smtp" in seg.raw.lower():
                ctx.add(RiskKind.EXTERNAL_COMMUNICATION, R_MAIL)
            else:
                ctx.add(*risk)


def _string_literals(raw: str) -> list[str]:
    return [a or b for a, b in re.findall(r"'([^']*)'|\"([^\"]*)\"", raw)]


def _static_call(ctx: _Ctx, seg: _Seg, type_name: str, member: str, is_call: bool) -> None:
    t = type_name.lower().replace("`", "")
    if t.startswith("system."):
        t = t[7:]
    m = member.lower()
    if t == "environment":
        if m == "setenvironmentvariable" and re.search(r"user|machine", seg.raw, re.I):
            ctx.add(RiskKind.SYSTEM, R_SYSTEM)
        elif m == "getenvironmentvariables":
            ctx.add(RiskKind.CREDENTIALS, R_ENV_DUMP)
        elif m in ("getenvironmentvariable", "setenvironmentvariable"):
            if any(is_secret_env_name(s) for s in _string_literals(seg.raw)):
                ctx.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        return
    if t == "convert":
        if m.startswith("frombase64"):
            ctx.add(RiskKind.OUT_OF_SCOPE, R_OBFUSCATED)
        return
    if t in ("scriptblock", "management.automation.scriptblock", "management.automation.powershell",
             "powershell", "runspaces.runspacefactory", "management.automation.runspaces.runspacefactory"):
        ctx.add(RiskKind.OUT_OF_SCOPE, R_OBFUSCATED)
        return
    if t.startswith(("reflection.", "runtime.interopservices", "activator", "appdomain",
                     "management.automation.")) or t in ("activator", "appdomain"):
        ctx.add(RiskKind.OUT_OF_SCOPE, R_OBFUSCATED)
        return
    if t in ("microsoft.win32.registry", "registry", "microsoft.win32.registrykey", "registrykey"):
        if is_call:
            ctx.add(RiskKind.SYSTEM, R_REGISTRY)
        return
    if t in ("io.file", "io.directory", "io.fileinfo", "io.directoryinfo", "file", "directory"):
        if not is_call:
            return
        if m == "delete":
            ctx.add(RiskKind.PERMANENT_DELETE, R_DELETE)
        elif m in _FILE_READ_METHODS:
            if any(_is_secret_path(s) for s in _string_literals(seg.raw)):
                ctx.add(RiskKind.CREDENTIALS, R_SECRET_FILE)
        else:
            ctx.add(RiskKind.OUT_OF_SCOPE, R_DOTNET)
        return
    if t.startswith("diagnostics.process"):
        if m == "start":
            ctx.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
        elif is_call and not m.startswith("getprocess") and not m.startswith("getcurrentprocess"):
            ctx.add(RiskKind.OUT_OF_SCOPE, R_DOTNET)
        return
    if t.startswith("net.mail"):
        ctx.add(RiskKind.EXTERNAL_COMMUNICATION, R_MAIL)
        return
    if t in ("windows.forms.clipboard", "clipboard") and m.startswith("get"):
        ctx.add(RiskKind.CREDENTIALS, R_CLIPBOARD)
        return
    if t in _SAFE_TYPES or not is_call:
        return
    ctx.add(RiskKind.OUT_OF_SCOPE, R_DOTNET)


# --- Código en línea (python -c, node -e…) ------------------------------------

_INLINE_DELETE = re.compile(
    r"shutil\s*\.\s*rmtree|\brmtree\b|os\s*\.\s*(?:remove|unlink|rmdir|removedirs)\b|\.unlink\s*\(|"
    r"\.rmdir\s*\(|\bfs\s*\.\s*(?:rm|rmSync|unlink|unlinkSync|rmdir|rmdirSync)\b|"
    r"fs\s*\.\s*promises\s*\.\s*(?:rm|unlink|rmdir)\b|\brimraf\b|File\s*\.\s*delete|FileUtils\s*\.\s*rm|"
    r"\bunlink\s*\(")
_INLINE_EXEC = re.compile(
    r"\bsubprocess\b|os\s*\.\s*(?:system|popen|exec\w*|spawn\w*|startfile)\b|\bchild_process\b|"
    r"\bexecSync\b|\bspawnSync\b|\bexecFile\w*|pty\s*\.\s*spawn|\bctypes\b|\bwinreg\b|__import__|"
    r"\bimportlib\b|\beval\s*\(|\bexec\s*\(|\bcompile\s*\(|\bFunction\s*\(|\bvm\s*\.\s*run|"
    r"\bsystem\s*\(|\bshell_exec\b|\bpassthru\b|\bproc_open\b|\bpopen\b|\bIO\s*\.\s*popen\b|%x\{")
_INLINE_SEND = re.compile(
    r"\b(?:requests|httpx|session|client)\s*\.\s*(?:post|put|patch|delete)\b|"
    r"method\s*[:=]\s*['\"](?:POST|PUT|PATCH|DELETE)|urlopen\s*\([^)]*data\s*=|\bsocket\s*\.|"
    r"\bnet\s*\.\s*(?:connect|createConnection)\b|\bdgram\b|\bXMLHttpRequest\b|\.upload\s*\(|"
    r"\bftplib\b|\bparamiko\b", re.I)
_INLINE_MAIL = re.compile(r"\bsmtplib\b|\bnodemailer\b|Net::SMTP|\bmail\s*\(", re.I)
_INLINE_ENV_DUMP = re.compile(
    r"os\s*\.\s*environ\b(?!\s*(?:\[|\.get\s*\(|\.setdefault|\.pop))|process\s*\.\s*env\b(?!\s*(?:\.|\[))|"
    r"\bENV\b(?!\s*\[)|\bgetenv\s*\(\s*\)|%ENV\b|\$_ENV\b(?!\s*\[)|\bprintenv\b")
_INLINE_OBF = re.compile(
    r"b64decode|base64\s*\.\s*\w*decode|\batob\s*\(|Buffer\s*\.\s*from\s*\([^)]*base64|fromCharCode|"
    r"codecs\s*\.\s*decode|marshal\s*\.\s*loads|pickle\s*\.\s*loads|zlib\s*\.\s*decompress|unpack\s*\(")


def _scan_inline(c: _Cmd, code: str) -> None:
    if _INLINE_DELETE.search(code):
        c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
    if _INLINE_EXEC.search(code):
        c.add(RiskKind.OUT_OF_SCOPE, R_INLINE_CODE)
    if _INLINE_OBF.search(code):
        c.add(RiskKind.OUT_OF_SCOPE, R_OBFUSCATED)
    if _INLINE_SEND.search(code):
        c.add(RiskKind.PUBLISH, R_NET_SEND)
    if _INLINE_MAIL.search(code):
        c.add(RiskKind.EXTERNAL_COMMUNICATION, R_MAIL)
    if _INLINE_ENV_DUMP.search(code):
        c.add(RiskKind.CREDENTIALS, R_ENV_DUMP)
    for literal in re.findall(r"['\"]([^'\"]{1,200})['\"]", code):
        if is_secret_env_name(literal) and re.fullmatch(r"[A-Za-z_][\w]*", literal):
            c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        elif _is_secret_path(literal) and ("." in literal or "\\" in literal or "/" in literal):
            c.add(RiskKind.CREDENTIALS, R_SECRET_FILE)


# --- Parámetros de PowerShell ------------------------------------------------


def _ps_param(tok: _Tok) -> tuple[str, str | None] | None:
    if tok.quoted or tok.op:
        return None
    v = tok.value
    if len(v) < 2 or v[0] != "-" or v[1].isdigit() or v == "--" or v[1] == "-":
        return None
    name, sep, attached = v[1:].partition(":")
    return name.lower(), (attached if sep else None)


def _resolve_param(given: str, known: Iterable[str]) -> str:
    known = tuple(known)
    if given in known:
        return given
    matches = [k for k in known if k.startswith(given)]
    if len(matches) == 1:
        return matches[0]
    return "?" + given


_PS_COMMON_VALUES = ("erroraction", "warningaction", "informationaction", "errorvariable",
                     "warningvariable", "informationvariable", "outvariable", "outbuffer",
                     "pipelinevariable", "encoding", "filter", "include", "exclude", "credential")
_PS_COMMON_SWITCHES = ("force", "recurse", "whatif", "confirm", "passthru", "verbose", "debug",
                       "nonewline", "append", "noclobber", "container", "raw", "wait", "asjob")


def _ps_split(args: list[_Tok], values: Iterable[str], switches: Iterable[str] = ()
              ) -> tuple[dict[str, list[_Tok]], list[list[_Tok]]]:
    value_params = tuple(values) + _PS_COMMON_VALUES
    switch_params = tuple(switches) + _PS_COMMON_SWITCHES
    known = value_params + switch_params
    named: dict[str, list[_Tok]] = {}
    slots: list[list[_Tok]] = []
    i = 0
    while i < len(args):
        t = args[i]
        p = _ps_param(t)
        if p is not None:
            given, attached = p
            full = _resolve_param(given, known)
            if full.startswith("?"):
                # Prefijo ambiguo (p. ej. -Ve: -Verb/-Verbose): gana el único
                # parámetro con valor, que es el que puede cargar riesgo.
                with_value = [name for name in value_params if name.startswith(given)]
                if len(with_value) == 1:
                    full = with_value[0]
            if attached is not None:
                named.setdefault(full, []).append(
                    _Tok(attached, attached, dynamic=t.dynamic or "$" in attached or "(" in attached))
                i += 1
                continue
            if full in switch_params:
                named.setdefault(full, [])
                i += 1
                continue
            vals: list[_Tok] = []
            j = i + 1
            if j < len(args) and _ps_param(args[j]) is None:
                vals.append(args[j])
                j += 1
                while j < len(args) and args[j].cont:
                    vals.append(args[j])
                    j += 1
            named.setdefault(full, []).extend(vals)
            i = j
            continue
        slot = [t]
        j = i + 1
        while j < len(args) and args[j].cont:
            slot.append(args[j])
            j += 1
        slots.append(slot)
        i = j
    return named, slots


def _looks_like_path(tok: _Tok) -> bool:
    v = tok.value
    return bool(tok.dynamic or re.match(r"^(?:[A-Za-z]:|\\\\|//|~|\.\.)", v) or "\\.." in v or "/.." in v)


# --- Manejadores ------------------------------------------------------------

_CMD_BUILTINS = frozenset({
    "del", "erase", "rd", "rmdir", "md", "mkdir", "copy", "move", "ren", "rename", "type", "cd",
    "chdir", "echo", "dir", "set", "start", "call", "pushd", "popd", "cls", "mklink", "title",
})
_CMD_STYLE = frozenset({
    "del", "erase", "rd", "rmdir", "md", "mkdir", "copy", "move", "ren", "rename", "type", "xcopy",
    "robocopy", "mklink", "attrib", "icacls", "cacls", "takeown", "findstr", "more", "sort",
    "replace", "expand", "compact", "tree", "where", "cipher", "format",
})


def _is_switch(c: _Cmd, tok: _Tok) -> bool:
    if tok.quoted or tok.op:
        return False
    v = tok.value
    if c.name in _CMD_STYLE or c.shell == "cmd":
        if re.match(r"^/[A-Za-z?][\w:+\-.]*$", v) and not re.match(r"^/(?:mnt|usr|tmp|home|etc|var|opt|bin)\b", v):
            return True
    return len(v) > 1 and v.startswith("-") and not re.match(r"^-\d", v)


def _paths_for(c: _Cmd, spec: "_MutSpec | None" = None) -> list[_Tok]:
    """Rutas que un comando que modifica archivos recibe."""
    if c.shell == "powershell" and spec is not None:
        named, slots = _ps_split(c.args, spec.paths + spec.values, spec.switches)
        out: list[_Tok] = []
        for key in spec.paths:
            out.extend(named.get(key, []))
        for key, vals in named.items():
            if key.startswith("?"):
                out.extend(v for v in vals if _looks_like_path(v))
        limit = len(slots) if spec.pos_paths is None else spec.pos_paths
        for slot in slots[:limit]:
            out.extend(slot)
        return out
    return [t for t in c.args if not _is_switch(c, t) and not t.op]


@dataclass(frozen=True)
class _MutSpec:
    paths: tuple[str, ...]
    values: tuple[str, ...] = ()
    switches: tuple[str, ...] = ()
    pos_paths: int | None = None


_PS_MUTATORS: dict[str, _MutSpec] = {
    "copy-item": _MutSpec(("path", "literalpath", "destination"), ("fromsession", "tosession")),
    "move-item": _MutSpec(("path", "literalpath", "destination")),
    "rename-item": _MutSpec(("path", "literalpath", "newname")),
    "new-item": _MutSpec(("path", "name", "target"), ("itemtype", "type", "value")),
    "set-content": _MutSpec(("path", "literalpath"), ("value", "stream", "delimiter"), pos_paths=1),
    "add-content": _MutSpec(("path", "literalpath"), ("value", "stream", "delimiter"), pos_paths=1),
    "clear-content": _MutSpec(("path", "literalpath"), ("stream",)),
    "out-file": _MutSpec(("filepath", "literalpath", "path"), ("inputobject", "width"), pos_paths=1),
    "tee-object": _MutSpec(("filepath", "literalpath"), ("variable", "inputobject"), pos_paths=1),
    "export-csv": _MutSpec(("path", "literalpath"), ("inputobject", "delimiter"), ("notypeinformation",), 1),
    "export-clixml": _MutSpec(("path", "literalpath"), ("inputobject", "depth"), pos_paths=1),
    "start-transcript": _MutSpec(("path", "literalpath", "outputdirectory"), pos_paths=1),
    "expand-archive": _MutSpec(("path", "literalpath", "destinationpath")),
    "compress-archive": _MutSpec(("path", "literalpath", "destinationpath"), ("compressionlevel",)),
    "set-item": _MutSpec(("path", "literalpath"), ("value",), pos_paths=1),
    "clear-item": _MutSpec(("path", "literalpath")),
    "mkdir": _MutSpec(("path",), ("name",)),
    "set-itemproperty": _MutSpec(("path", "literalpath"), ("name", "value", "type"), pos_paths=1),
    "new-itemproperty": _MutSpec(("path", "literalpath"), ("name", "value", "propertytype", "type"), pos_paths=1),
    "remove-itemproperty": _MutSpec(("path", "literalpath"), ("name",), pos_paths=1),
    "rename-itemproperty": _MutSpec(("path", "literalpath"), ("name", "newname"), pos_paths=1),
    "clear-itemproperty": _MutSpec(("path", "literalpath"), ("name",), pos_paths=1),
    "copy-itemproperty": _MutSpec(("path", "literalpath", "destination"), ("name",), pos_paths=2),
    "move-itemproperty": _MutSpec(("path", "literalpath", "destination"), ("name",), pos_paths=2),
}
# Cmdlets cuyo origen puede llegar por la tubería (rutas de otro comando).
_PIPE_SOURCED = frozenset({"copy-item", "move-item", "rename-item", "clear-content", "set-item", "clear-item",
                           "set-itemproperty", "new-itemproperty", "remove-itemproperty",
                           "rename-itemproperty", "clear-itemproperty", "copy-itemproperty",
                           "move-itemproperty"})
_PLAIN_MUTATORS = frozenset({
    "copy", "xcopy", "move", "ren", "rename", "mkdir", "md", "mklink", "replace", "expand", "compact",
    "cp", "mv", "touch", "ln", "tee", "install", "truncate", "mktemp",
})


def _h_mutate(c: _Cmd) -> None:
    spec = _PS_MUTATORS.get(c.name)
    if c.shell != "powershell" and c.name in _PS_MUTATORS and c.name not in _PLAIN_MUTATORS:
        spec = _PS_MUTATORS[c.name]
    if c.shell == "powershell" and spec is None and c.name in _PLAIN_MUTATORS:
        spec = _MutSpec(("path", "literalpath", "destination"))
    if spec is not None and c.shell != "powershell":
        paths = _paths_for(_Cmd(c.ctx, c.name, c.raw_name, c.args, "powershell", c.seg, c.depth, c.taint), spec)
    else:
        paths = _paths_for(c, spec)
    if c.name == "copy-item" and c.shell == "powershell":
        named, _ = _ps_split(c.args, ("path", "literalpath", "destination", "fromsession", "tosession"))
        if "fromsession" in named or "tosession" in named:
            c.add(RiskKind.OUT_OF_SCOPE, R_REMOTE)
    if c.name == "new-item":
        named, _ = _ps_split(c.args, ("path", "name", "target", "itemtype", "type", "value"))
        kind = " ".join(t.value.lower() for t in named.get("itemtype", []) + named.get("type", []))
        if any(k in kind for k in ("symbolic", "junction", "hard")):
            paths.extend(named.get("value", []))
    if c.name.endswith("itemproperty"):
        named, _ = _ps_split(c.args, ("path", "literalpath", "destination", "name", "value", "type", "propertytype"))
        names = " ".join(t.value.lower() for t in named.get("name", []))
        if "attributes" in names or "isreadonly" in names:
            c.add(RiskKind.PERMISSIONS, R_PERMISSIONS)
    for tok in paths:
        c.write_path(tok)
        if _is_secret_path(tok.value):
            c.add(RiskKind.CREDENTIALS, R_SECRET_FILE)
    if c.seg.piped_in and c.taint:
        # La tubería trae rutas de fuera: si el origen no está explícito, son
        # esas rutas las que se van a modificar.
        if not paths:
            c.add(RiskKind.OUT_OF_SCOPE, R_OUTSIDE_WRITE)
        elif c.name in _PIPE_SOURCED and c.shell == "powershell":
            named, slots = _ps_split(c.args, ("path", "literalpath", "destination", "newname", "name", "value"))
            if not (named.get("path") or named.get("literalpath") or slots):
                c.add(RiskKind.OUT_OF_SCOPE, R_OUTSIDE_WRITE)


def _h_delete(c: _Cmd) -> None:
    if c.shell == "powershell" or c.name == "remove-item":
        named, slots = _ps_split(c.args, ("path", "literalpath", "stream"))
        paths = named.get("path", []) + named.get("literalpath", []) + [t for s in slots for t in s]
        for key, vals in named.items():
            if key.startswith("?"):
                paths.extend(v for v in vals if _looks_like_path(v))
    elif c.shell == "posix" or c.name in ("rm", "unlink", "shred", "srm", "rimraf"):
        paths = c.positionals()
    else:
        paths = [t for t in c.args if not _is_switch(c, t)]
    if paths and all(not t.dynamic and (_locate(t.value, c.ctx.cwd) or ("",))[0] == "drive"
                     and _locate(t.value, c.ctx.cwd)[1] in _HARMLESS_DRIVES for t in paths):
        return  # quitar variables o funciones de la sesión
    c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
    for tok in paths:
        c.write_path(tok)
    if not paths and c.seg.piped_in and c.taint:
        c.add(RiskKind.OUT_OF_SCOPE, R_OUTSIDE_WRITE)


def _h_robocopy(c: _Cmd) -> None:
    pos = [t for t in c.args if not _is_switch(c, t)]
    for tok in pos[:2]:
        c.write_path(tok)
    for tok in c.args:
        low = tok.value.lower()
        if low in ("/mir", "/purge"):
            c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
        m = re.match(r"^/(?:unilog|log|tee)?\+?:(.+)$", tok.value, re.I) if low.startswith(("/log", "/unilog")) else None
        if m:
            c.write_path(_Tok(m.group(1), m.group(1)))


def _h_read(c: _Cmd) -> None:
    for tok in c.args:
        if tok.op:
            continue
        param = _ps_param(tok)
        if param is not None and param[1] is not None:  # -Path:valor
            c.read_path(_Tok(param[1], param[1], dynamic=tok.dynamic))
            continue
        if _is_switch(c, tok):
            continue
        c.read_path(tok)


def _h_cd(c: _Cmd) -> None:
    ctx = c.ctx
    if c.shell == "powershell" or c.name in ("set-location", "push-location"):
        named, slots = _ps_split(c.args, ("path", "literalpath", "stackname"))
        targets = named.get("path", []) + named.get("literalpath", []) + [t for s in slots[:1] for t in s]
    else:
        vals = [t for t in c.args if t.value.lower() != "/d" and not (c.shell == "posix" and t.value.startswith("-"))]
        if len(vals) > 1 and c.shell == "cmd" and not any(t.quoted for t in vals):
            joined = " ".join(t.value for t in vals)
            vals = [_Tok(joined, joined, dynamic=any(t.dynamic for t in vals))]
        targets = vals[:1]
    if c.name in ("pushd", "push-location"):
        ctx.stack.append(ctx.cwd)
    if not targets:
        if c.shell in ("powershell", "posix") and c.name not in ("pushd", "push-location"):
            ctx.add(RiskKind.OUT_OF_SCOPE, R_OUTSIDE_CD)  # sin argumentos: carpeta personal
            ctx.cwd = ("unknown",)
        return
    tok = targets[0]
    if tok.dynamic or tok.value in ("-", "+"):
        ctx.add(RiskKind.OUT_OF_SCOPE, R_UNVERIFIABLE_PATH)
        ctx.cwd = ("unknown",)
        return
    loc = _locate(tok.value, ctx.cwd, posix=c.shell == "posix")
    if loc is None:
        ctx.add(RiskKind.OUT_OF_SCOPE, R_OUTSIDE_CD)
        ctx.cwd = ("unknown",)
        return
    if loc[0] == "drive":
        if loc[1] in _REGISTRY_DRIVES:
            ctx.add(RiskKind.SYSTEM, R_REGISTRY)
        elif loc[1] not in _HARMLESS_DRIVES:
            ctx.add(RiskKind.OUT_OF_SCOPE, R_OUTSIDE_CD)
        ctx.cwd = loc
        return
    _check_protected(ctx, loc)
    if not ctx.inside(loc):
        ctx.add(RiskKind.OUT_OF_SCOPE, R_OUTSIDE_CD)
    ctx.cwd = loc


def _h_popd(c: _Cmd) -> None:
    if c.ctx.stack:
        c.ctx.cwd = c.ctx.stack.pop()


def _h_drive_switch(c: _Cmd) -> None:
    c.add(RiskKind.OUT_OF_SCOPE, R_OUTSIDE_CD)
    c.ctx.cwd = ("unknown",)


def _check_cd_like(c: _Cmd, tok: _Tok) -> None:
    if tok.dynamic:
        c.add(RiskKind.OUT_OF_SCOPE, R_UNVERIFIABLE_PATH)
        return
    loc = _locate(tok.value, c.ctx.cwd, posix=c.shell == "posix")
    _check_protected(c.ctx, loc)
    if loc is None or loc[0] == "drive" or not c.ctx.inside(loc):
        c.add(RiskKind.OUT_OF_SCOPE, R_OUTSIDE_CD)


def _h_set_cmd(c: _Cmd) -> None:
    if c.shell == "posix":
        if not c.args:
            c.add(RiskKind.CREDENTIALS, R_ENV_DUMP)
        return
    if not c.args:
        c.add(RiskKind.CREDENTIALS, R_ENV_DUMP)
        return
    first = c.args[0].value.lower()
    if first in ("/a", "/p"):
        return
    joined = " ".join(t.value for t in c.args)
    if "=" in joined:
        name = joined.split("=", 1)[0].strip().strip('"')
        if is_secret_env_name(name):
            c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        return
    c.add(RiskKind.CREDENTIALS, R_ENV_DUMP)


def _h_env_posix(c: _Cmd) -> None:
    i = 0
    args = c.args
    while i < len(args):
        v = args[i].value
        if v in ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"):
            i += 2
            continue
        if v.startswith("-") or (re.match(r"^[A-Za-z_]\w*=", v) and not args[i].quoted):
            i += 1
            continue
        break
    rest = args[i:]
    if rest:
        c.nested_tokens(rest, "posix" if c.shell == "posix" else c.shell)
    else:
        c.add(RiskKind.CREDENTIALS, R_ENV_DUMP)


def _h_export_posix(c: _Cmd) -> None:
    if not c.args or c.lows() in (["-p"], ["-x"], ["-px"]):
        c.add(RiskKind.CREDENTIALS, R_ENV_DUMP)


def _h_declare(c: _Cmd) -> None:
    lows = c.lows()
    if not [v for v in lows if not v.startswith("-")] and any(v in ("-x", "-p", "-px", "-xp") for v in lows):
        c.add(RiskKind.CREDENTIALS, R_ENV_DUMP)


def _h_compgen(c: _Cmd) -> None:
    if "-e" in c.lows() or "-v" in c.lows():
        c.add(RiskKind.CREDENTIALS, R_ENV_DUMP)


# git -------------------------------------------------------------------------

_GIT_READONLY = frozenset({
    "status", "diff", "log", "show", "blame", "annotate", "grep", "ls-files", "ls-tree", "ls-remote",
    "rev-parse", "rev-list", "describe", "shortlog", "cat-file", "show-ref", "for-each-ref",
    "show-branch", "range-diff", "cherry", "whatchanged", "merge-base", "name-rev", "count-objects",
    "fsck", "verify-commit", "verify-tag", "check-ignore", "check-attr", "check-ref-format", "var",
    "help", "version", "difftool", "fetch", "request-pull", "archive", "format-patch", "diff-tree",
    "diff-files", "diff-index", "get-tar-commit-id", "show-index", "verify-pack", "column",
    "hash-object", "init", "clone", "bundle", "--version", "-v", "--help", "-h",
})


def _git_opt_value(v: str, args: list[_Tok], i: int) -> tuple[_Tok | None, int]:
    if "=" in v:
        value = v.split("=", 1)[1]
        return _Tok(value, value), i + 1
    if i + 1 < len(args):
        return args[i + 1], i + 2
    return None, i + 1


def _h_git(c: _Cmd) -> None:
    args = c.args
    i = 0
    while i < len(args):
        t = args[i]
        v = t.value
        if v == "-C":
            if i + 1 < len(args):
                _check_cd_like(c, args[i + 1])
            i += 2
            continue
        if v == "-c" or v.startswith(("--config-env", "--exec-path", "--upload-pack", "--receive-pack")):
            c.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
            i += 2 if v == "-c" else 1
            continue
        if v.startswith(("--git-dir", "--work-tree")):
            tok, i = _git_opt_value(v, args, i)
            if tok is not None:
                _check_cd_like(c, tok)
            continue
        if v.startswith("-") and not t.quoted:
            i += 1
            continue
        break
    if i >= len(args):
        return
    sub = args[i].value.lower()
    rest = args[i + 1:]
    lows = [t.value.lower() for t in rest]
    vals = [t.value for t in rest]
    for v in lows:
        if v.startswith(("--upload-pack", "--receive-pack", "--exec=", "--config", "--template")) or \
                (sub == "clone" and v in ("-u", "-c")):
            c.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
    pos = c.positionals(args=rest, value_opts=("-m", "-F", "--message", "--file", "-b", "-B", "--branch",
                                               "--contains", "--no-contains", "--merged", "--no-merged",
                                               "--points-at", "--sort", "--format", "--depth", "--origin",
                                               "-o", "--output", "-u", "--set-upstream-to"))
    pvals = [p.value.lower() for p in pos]
    short = "".join(v[1:] for v in vals if re.fullmatch(r"-[A-Za-z]+", v))
    if sub.startswith("credential"):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        return
    if sub in ("send-email", "imap-send"):
        c.add(RiskKind.EXTERNAL_COMMUNICATION, R_MAIL)
        return
    if sub in ("daemon", "instaweb"):
        c.add(RiskKind.PUBLISH, R_EXPOSE)
        return
    if sub == "push":
        if "--dry-run" in lows or "n" in short:
            return
        c.add(RiskKind.PUBLISH, R_PUBLISH)
        if any(v.startswith(("--force", "--mirror", "--delete", "--prune")) for v in lows) or \
                "f" in short or "d" in short or any(p.value.startswith(("+", ":")) for p in pos[1:]):
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "clean":
        if "--dry-run" in lows or "n" in short:
            return
        c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
        return
    if sub == "rm":
        if "--dry-run" in lows or "n" in short:
            return
        if "--cached" not in lows:
            c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "commit":
        if "--dry-run" not in lows:
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "restore":
        staged = "--staged" in lows or "S" in short
        worktree = "--worktree" in lows or "W" in short
        if not staged or worktree:
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "stash":
        if pvals and pvals[0] in ("list", "show"):
            return
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "tag":
        if "-d" in lows or "--delete" in lows or "-f" in lows or "--force" in lows:
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        elif pos and not any(v in ("-l", "--list", "-v", "--verify") for v in lows):
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "branch":
        if any(v in ("--delete", "--move", "--copy", "--force", "-f") for v in lows) or \
                any(ch in short for ch in "dDMCf"):
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "config":
        reads = ("--get", "--get-all", "--get-regexp", "--get-urlmatch", "-l", "--list", "--get-color",
                 "--get-colorbool", "--show-origin", "--show-scope", "--name-only")
        writes = ("--unset", "--unset-all", "--add", "--replace-all", "--rename-section",
                  "--remove-section", "-e", "--edit")
        joined = " ".join(lows)
        if "credential" in joined or "token" in joined or "password" in joined:
            c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        key_pos = [p for p in pvals if p not in ("get", "list")]
        is_read = (any(v in reads for v in lows) or (pvals and pvals[0] in ("get", "list"))
                   or (len(key_pos) <= 1 and not any(v in writes for v in lows)))
        if is_read and not any(v in writes for v in lows):
            return
        if "--global" in lows or "--system" in lows:
            c.add(RiskKind.SYSTEM, R_SYSTEM)
        else:
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "remote":
        if not pvals or pvals[0] in ("show", "get-url", "update"):
            return
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "reflog":
        if pvals and pvals[0] in ("expire", "delete", "drop"):
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "worktree":
        if pvals and pvals[0] == "list":
            return
        if pvals and pvals[0] == "add":
            for p in pos[1:2]:
                c.write_path(p)
            return
        if pvals and pvals[0] == "remove":
            c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub in ("notes", "sparse-checkout"):
        if not pvals or pvals[0] in ("list", "show"):
            return
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "submodule":
        if not pvals or pvals[0] in ("status", "summary"):
            return
        if pvals[0] == "foreach":
            payload = [t for t in pos[1:]]
            if payload:
                c.nested_text(" ".join(t.value for t in payload), "posix")
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "lfs":
        head = pvals[0] if pvals else ""
        if head in ("", "ls-files", "status", "env", "version", "logs", "fsck", "track", "locks", "untrack"):
            return
        if head == "push":
            c.add(RiskKind.PUBLISH, R_PUBLISH)
        elif head in ("install", "uninstall"):
            c.add(RiskKind.INSTALL, R_INSTALL)
        else:
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "symbolic-ref":
        if len(pos) >= 2 or "-d" in lows or "--delete" in lows:
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "apply":
        if any(v in ("--check", "--stat", "--numstat", "--summary") for v in lows) and "--apply" not in lows:
            return
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "maintenance":
        if pvals and pvals[0] in ("start", "register", "unregister", "stop"):
            c.add(RiskKind.SYSTEM, R_SERVICES)
        else:
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "clone":
        if len(pos) >= 2:
            c.write_path(pos[1])
        return
    if sub == "init":
        for p in pos[:1]:
            c.write_path(p)
        return
    if sub == "rebase":
        for index, t in enumerate(rest):
            if t.value in ("-x", "--exec") and index + 1 < len(rest):
                c.nested_text(rest[index + 1].value, "posix")
            elif t.value.startswith("--exec="):
                c.nested_text(t.value.split("=", 1)[1], "posix")
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub == "bisect":
        if pvals and pvals[0] == "run" and len(pos) > 1:
            c.nested_tokens(pos[1:], "posix")
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        return
    if sub in _GIT_READONLY:
        return
    c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)


# gh / glab / hub --------------------------------------------------------------

_GH_READ_VERBS = frozenset({"list", "ls", "view", "status", "diff", "checks", "download", "watch",
                            "browse", "search", "verify", "--help", "-h", "help"})


def _h_gh(c: _Cmd) -> None:
    pos = c.positionals(value_opts=("-R", "--repo", "--hostname", "-X", "--method", "-f", "-F", "--field",
                                    "--raw-field", "--input", "-H", "--header", "-q", "--jq", "-t",
                                    "--template", "-b", "--body", "-B", "--base", "--title", "-T",
                                    "--label", "-l", "-a", "--assignee", "-L", "--limit", "-s", "--state",
                                    "--json"))
    lows = c.lows()
    group = pos[0].value.lower() if pos else ""
    verb = pos[1].value.lower() if len(pos) > 1 else ""
    if group in ("", "help", "version", "status", "browse", "search", "completion", "--version"):
        return
    if group == "auth":
        if verb == "status" and not any(v in ("-t", "--show-token") for v in lows):
            return
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        return
    if group in ("secret", "ssh-key", "gpg-key"):
        if verb in ("list", "ls"):
            return
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        c.add(RiskKind.PUBLISH, R_PUBLISH)
        return
    if group == "api":
        method = None
        for index, v in enumerate(c.args):
            if v.value in ("-X", "--method") and index + 1 < len(c.args):
                method = c.args[index + 1].value.upper()
            elif v.value.startswith("--method="):
                method = v.value.split("=", 1)[1].upper()
        fields = any(v in ("-f", "-F", "--field", "--raw-field", "--input") or
                     v.startswith(("--field=", "--raw-field=", "--input=")) for v in lows)
        if (method and method not in ("GET", "HEAD")) or fields:
            c.add(RiskKind.PUBLISH, R_PUBLISH)
        return
    if group in ("pr", "issue"):
        if verb in ("comment", "review"):
            c.add(RiskKind.EXTERNAL_COMMUNICATION, R_MAIL)
        elif verb == "checkout":
            c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
        elif verb not in _GH_READ_VERBS:
            c.add(RiskKind.PUBLISH, R_PUBLISH)
        return
    if group in ("extension", "extensions", "ext"):
        if verb in ("install", "upgrade", "remove"):
            c.add(RiskKind.INSTALL, R_INSTALL)
        return
    if group in ("codespace", "cs"):
        if verb not in _GH_READ_VERBS:
            c.add(RiskKind.OUT_OF_SCOPE, R_REMOTE)
        return
    if group == "repo" and verb == "clone":
        if len(pos) > 3:
            c.write_path(pos[3])
        return
    if verb in _GH_READ_VERBS:
        return
    c.add(RiskKind.PUBLISH, R_PUBLISH)


# Paquetes --------------------------------------------------------------------

_NPM_INSTALL = frozenset({
    "install", "i", "in", "ins", "inst", "insta", "instal", "isnt", "isnta", "isntal", "isntall", "add",
    "ci", "clean-install", "ic", "install-clean", "isntall-clean", "install-test", "it",
    "install-ci-test", "cit", "update", "up", "upgrade", "udpate", "uninstall", "unlink", "remove",
    "rm", "r", "un", "link", "ln", "dedupe", "ddp", "prune", "rebuild", "rb", "exec", "x", "create",
})
_NPM_PUBLISH = frozenset({"publish", "unpublish", "deprecate", "dist-tag", "dist-tags", "owner",
                          "author", "access", "team", "org", "hook", "star", "unstar"})
_NPM_CREDS = frozenset({"login", "adduser", "add-user", "logout", "token"})
_NPM_VALUE_OPTS = ("--prefix", "-C", "--registry", "--workspace", "-w", "--cache", "--userconfig",
                   "--globalconfig", "--loglevel", "--filter", "--dir", "-F", "--package", "-p", "--call", "-c")


def _after_double_dash(args: list[_Tok]) -> list[_Tok] | None:
    for index, t in enumerate(args):
        if t.value == "--" and not t.quoted:
            return args[index + 1:]
    return None


def _h_npm(c: _Cmd) -> None:
    pos = c.positionals(value_opts=_NPM_VALUE_OPTS)
    lows = c.lows()
    sub = pos[0].value.lower() if pos else ""
    if not sub:
        return
    if sub in ("init", "innit"):
        if len(pos) > 1:
            c.add(RiskKind.INSTALL, R_INSTALL)
        return
    if sub in _NPM_INSTALL or (sub == "audit" and "fix" in [p.value.lower() for p in pos[1:]]):
        c.add(RiskKind.INSTALL, R_INSTALL)
        if sub in ("exec", "x"):
            rest = _after_double_dash(c.args)
            _npx_rest(c, rest if rest is not None else pos[1:])
        return
    if sub in _NPM_PUBLISH:
        c.add(RiskKind.PUBLISH, R_PUBLISH)
        return
    if sub in _NPM_CREDS:
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        return
    if sub in ("config", "c") and len(pos) > 1 and pos[1].value.lower() in ("set", "delete", "edit", "fix"):
        joined = " ".join(lows)
        if "auth" in joined or "token" in joined or "password" in joined:
            c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        c.add(RiskKind.SYSTEM, R_SYSTEM)
        return
    if sub == "version" and len(pos) > 1 and "--no-git-tag-version" not in lows:
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)


def _npx_rest(c: _Cmd, rest: list[_Tok]) -> None:
    """Lo que `npm exec`/`npm x` van a ejecutar, sin sus opciones iniciales."""
    i = 0
    while i < len(rest) and rest[i].value.startswith("-") and not rest[i].quoted:
        i += 1
    if i < len(rest):
        c.nested_tokens(rest[i:])


def _h_npx(c: _Cmd) -> None:
    args = c.args
    lows = c.lows()
    installs = not any(v in ("--no-install", "--no", "--offline") for v in lows)
    i = 0
    rest: list[_Tok] = []
    while i < len(args):
        v = args[i].value
        if v in ("-p", "--package"):
            i += 2
            continue
        if v in ("-c", "--call") and i + 1 < len(args):
            c.nested_text(args[i + 1].value, "cmd")
            i += 2
            continue
        if v.startswith("-") and not args[i].quoted:
            i += 1
            continue
        rest = args[i:]
        break
    if installs:
        c.add(RiskKind.INSTALL, R_INSTALL)
    if rest:
        c.nested_tokens(rest)


def _h_pnpm(c: _Cmd) -> None:
    pos = c.positionals(value_opts=_NPM_VALUE_OPTS)
    sub = pos[0].value.lower() if pos else ""
    if sub in ("add", "install", "i", "update", "up", "upgrade", "remove", "rm", "uninstall", "un",
               "unlink", "link", "ln", "import", "dlx", "create", "fetch", "rebuild", "rb", "prune",
               "dedupe", "patch-commit", "setup", "self-update", "env", "store", "install-test", "it"):
        c.add(RiskKind.INSTALL, R_INSTALL)
        if sub == "dlx" and len(pos) > 1:
            c.nested_tokens(pos[1:])
        return
    if sub == "publish":
        c.add(RiskKind.PUBLISH, R_PUBLISH)
    elif sub in ("login", "logout", "adduser"):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
    elif sub == "exec" and len(pos) > 1:
        c.nested_tokens(pos[1:])


def _h_yarn(c: _Cmd) -> None:
    pos = c.positionals(value_opts=_NPM_VALUE_OPTS + ("--cwd",))
    sub = pos[0].value.lower() if pos else ""
    if not sub:
        if not any(v in ("--version", "-v", "--help", "-h") for v in c.lows()):
            c.add(RiskKind.INSTALL, R_INSTALL)
        return
    if sub in ("install", "add", "remove", "upgrade", "up", "upgrade-interactive", "dlx", "create",
               "global", "link", "unlink", "import", "set", "plugin", "dedupe", "patch-commit"):
        c.add(RiskKind.INSTALL, R_INSTALL)
        if sub == "dlx" and len(pos) > 1:
            c.nested_tokens(pos[1:])
        return
    if sub == "publish" or (sub == "npm" and len(pos) > 1 and pos[1].value.lower() == "publish"):
        c.add(RiskKind.PUBLISH, R_PUBLISH)
    elif sub in ("login", "logout") or (sub == "npm" and len(pos) > 1 and pos[1].value.lower() in ("login", "logout")):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
    elif sub == "version":
        c.add(RiskKind.DESTRUCTIVE_VCS, R_VCS)
    elif sub == "exec" and len(pos) > 1:
        c.nested_tokens(pos[1:])


def _h_bun(c: _Cmd) -> None:
    pos = c.positionals(value_opts=("--cwd", "-p", "--port"))
    sub = pos[0].value.lower() if pos else ""
    if sub in ("install", "i", "add", "a", "remove", "rm", "update", "upgrade", "link", "unlink",
               "create", "c", "x", "pm", "patch-commit"):
        c.add(RiskKind.INSTALL, R_INSTALL)
        if sub == "x" and len(pos) > 1:
            c.nested_tokens(pos[1:])
    elif sub == "publish":
        c.add(RiskKind.PUBLISH, R_PUBLISH)
    elif any(v in ("-e", "--eval", "-p", "--print") for v in c.lows()):
        for index, t in enumerate(c.args):
            if t.value in ("-e", "--eval", "-p", "--print") and index + 1 < len(c.args):
                _scan_inline(c, c.args[index + 1].value)


def _h_install_runner(c: _Cmd) -> None:
    """bunx, pnpx, uvx: siempre pueden descargar; se clasifica lo que ejecutan."""
    c.add(RiskKind.INSTALL, R_INSTALL)
    args = c.args
    i = 0
    while i < len(args):
        v = args[i].value
        if v in ("--from", "--with", "-p", "--python", "--package", "--index", "--index-url", "-w"):
            i += 2
            continue
        if v.startswith("-") and not args[i].quoted:
            i += 1
            continue
        break
    if i < len(args):
        c.nested_tokens(args[i:])


_PIP_VALUE_OPTS = ("-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-t", "--target",
                   "--prefix", "--root", "-i", "--index-url", "--extra-index-url", "-f", "--find-links",
                   "--python", "--log", "--cache-dir", "--src", "--upgrade-strategy", "--platform",
                   "--python-version", "--implementation", "--abi", "-d", "--dest", "--progress-bar",
                   "--proxy", "--retries", "--timeout", "--exists-action", "--trusted-host", "--cert",
                   "--client-cert", "--config-settings", "-C")


def _h_pip(c: _Cmd) -> None:
    pos = c.positionals(value_opts=_PIP_VALUE_OPTS)
    sub = pos[0].value.lower() if pos else ""
    if sub in ("install", "uninstall", "download", "wheel"):
        c.add(RiskKind.INSTALL, R_INSTALL)
    elif sub == "config" and len(pos) > 1 and pos[1].value.lower() in ("set", "unset", "edit"):
        c.add(RiskKind.SYSTEM, R_SYSTEM)


def _h_pipx(c: _Cmd) -> None:
    pos = c.positionals(value_opts=("--python", "--spec", "--index-url", "--pip-args"))
    sub = pos[0].value.lower() if pos else ""
    if sub in ("list", "environment", "completions", "") or sub.startswith("--"):
        return
    c.add(RiskKind.INSTALL, R_INSTALL)
    if sub == "run" and len(pos) > 1:
        c.nested_tokens(pos[1:])


def _h_uv(c: _Cmd) -> None:
    value_opts = ("--with", "--python", "-p", "--project", "--directory", "--package", "--extra", "--group",
                  "--env-file", "--index", "--index-url", "--default-index", "--from", "-w", "--with-requirements")
    pos = c.positionals(value_opts=value_opts)
    sub = pos[0].value.lower() if pos else ""
    second = pos[1].value.lower() if len(pos) > 1 else ""
    lows = c.lows()
    if sub == "pip":
        if second in ("install", "uninstall", "sync"):
            c.add(RiskKind.INSTALL, R_INSTALL)
        return
    if sub in ("add", "remove", "sync", "lock", "self"):
        c.add(RiskKind.INSTALL, R_INSTALL)
        return
    if sub == "tool":
        if second in ("install", "upgrade", "uninstall", "run"):
            c.add(RiskKind.INSTALL, R_INSTALL)
            if second == "run" and len(pos) > 2:
                c.nested_tokens(pos[2:])
        return
    if sub == "python" and second in ("install", "uninstall", "upgrade"):
        c.add(RiskKind.INSTALL, R_INSTALL)
        return
    if sub == "publish":
        c.add(RiskKind.PUBLISH, R_PUBLISH)
        return
    if sub == "run":
        if any(v in ("--with", "--with-requirements") or v.startswith("--with=") for v in lows):
            c.add(RiskKind.INSTALL, R_INSTALL)
        if len(pos) > 1:
            c.nested_tokens(pos[1:])


def _h_pymanager(c: _Cmd) -> None:
    """poetry, pdm, pipenv, hatch, flit, conda y parecidos."""
    pos = c.positionals(value_opts=("-n", "--name", "-p", "--prefix", "-c", "--channel", "--env", "-e",
                                    "--directory", "-C", "--project", "-r", "--repository"))
    sub = pos[0].value.lower() if pos else ""
    second = pos[1].value.lower() if len(pos) > 1 else ""
    if sub in ("add", "install", "remove", "uninstall", "update", "upgrade", "lock", "sync", "self",
               "create", "clean", "inject") or (sub == "env" and second in ("create", "update", "remove")):
        c.add(RiskKind.INSTALL, R_INSTALL)
        return
    if sub in ("publish", "upload"):
        c.add(RiskKind.PUBLISH, R_PUBLISH)
        return
    if sub == "config":
        joined = " ".join(c.lows())
        if "http-basic" in joined or "pypi-token" in joined or "token" in joined or "password" in joined:
            c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        elif len(pos) > 2 or "--unset" in c.lows():
            c.add(RiskKind.SYSTEM, R_SYSTEM)
        return
    if sub in ("run", "exec") and len(pos) > 1:
        c.nested_tokens(pos[1:])


def _h_cargo(c: _Cmd) -> None:
    pos = c.positionals(value_opts=("-p", "--package", "--manifest-path", "--target", "-j", "--jobs",
                                    "--features", "-F", "--bin", "--example", "--profile", "--color"))
    sub = pos[0].value.lower() if pos else ""
    if sub in ("install", "uninstall", "add", "remove", "rm"):
        c.add(RiskKind.INSTALL, R_INSTALL)
    elif sub in ("publish", "yank", "owner"):
        c.add(RiskKind.PUBLISH, R_PUBLISH)
    elif sub in ("login", "logout"):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)


def _h_go(c: _Cmd) -> None:
    pos = c.positionals()
    sub = pos[0].value.lower() if pos else ""
    second = pos[1].value.lower() if len(pos) > 1 else ""
    if sub in ("install", "get") or (sub == "mod" and second in ("download", "tidy", "get")):
        c.add(RiskKind.INSTALL, R_INSTALL)
    elif sub == "env" and "-w" in c.lows():
        c.add(RiskKind.SYSTEM, R_SYSTEM)


def _h_dotnet(c: _Cmd) -> None:
    pos = c.positionals(value_opts=("-c", "--configuration", "-f", "--framework", "-o", "--output",
                                    "-r", "--runtime", "-v", "--verbosity", "--project", "-p", "-s", "--source",
                                    "--version", "--filter", "-l", "--logger", "-a", "--arch"))
    sub = pos[0].value.lower() if pos else ""
    second = pos[1].value.lower() if len(pos) > 1 else ""
    third = pos[2].value.lower() if len(pos) > 2 else ""
    if sub == "tool" and second in ("install", "update", "uninstall", "restore", "run"):
        c.add(RiskKind.INSTALL, R_INSTALL)
    elif sub in ("add", "remove") and (second == "package" or third == "package"):
        c.add(RiskKind.INSTALL, R_INSTALL)
    elif sub == "new" and second in ("install", "uninstall", "update"):
        c.add(RiskKind.INSTALL, R_INSTALL)
    elif sub == "workload" and second in ("install", "update", "uninstall", "repair", "restore"):
        c.add(RiskKind.INSTALL, R_INSTALL)
    elif sub == "nuget" and second in ("push", "delete"):
        c.add(RiskKind.PUBLISH, R_PUBLISH)
    elif sub == "nuget" and second in ("add", "update") and any(v in ("-p", "--password") for v in c.lows()):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
    elif sub == "dev-certs" and any(v in ("--trust", "--clean", "-t") for v in c.lows()):
        c.add(RiskKind.SYSTEM, R_SYSTEM)


def _h_gem(c: _Cmd) -> None:
    pos = c.positionals()
    sub = pos[0].value.lower() if pos else ""
    if c.name in ("bundle", "bundler"):
        if sub in ("", "install", "add", "update", "remove", "lock"):
            c.add(RiskKind.INSTALL, R_INSTALL)
        elif sub == "exec" and len(pos) > 1:
            c.nested_tokens(pos[1:])
        return
    if sub in ("install", "uninstall", "update", "i"):
        c.add(RiskKind.INSTALL, R_INSTALL)
    elif sub in ("push", "yank", "owner"):
        c.add(RiskKind.PUBLISH, R_PUBLISH)
    elif sub in ("signin", "signout"):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)


_PKG_READ = frozenset({
    "", "search", "find", "list", "ls", "show", "view", "info", "status", "home", "cat", "which", "help",
    "checkup", "export", "prefix", "outdated", "policy", "depends", "rdepends", "--version", "-v",
    "--info", "hash", "validate", "features", "doctor",
})


def _h_pkgmgr(c: _Cmd) -> None:
    """winget, choco, scoop, apt, brew y otros gestores del sistema."""
    pos = c.positionals(value_opts=("--id", "--source", "-s", "--version", "--scope"))
    sub = pos[0].value.lower() if pos else ""
    if c.name == "pacman":
        if any(re.match(r"^-[SRU]", v) or v in ("--sync", "--remove", "--upgrade") for v in c.lows()):
            c.add(RiskKind.INSTALL, R_INSTALL)
        return
    if sub in _PKG_READ:
        return
    c.add(RiskKind.INSTALL, R_INSTALL)


def _h_deno(c: _Cmd) -> None:
    pos = c.positionals()
    sub = pos[0].value.lower() if pos else ""
    if sub in ("install", "add", "remove", "uninstall", "upgrade"):
        c.add(RiskKind.INSTALL, R_INSTALL)
    elif sub == "publish":
        c.add(RiskKind.PUBLISH, R_PUBLISH)
    elif sub == "eval" and len(pos) > 1:
        _scan_inline(c, pos[1].value)


# Intérpretes -------------------------------------------------------------------

_DELEGATED_MODULES = frozenset({"pipx", "uv", "poetry", "pdm", "twine", "conda", "hatch", "flit", "pipenv"})


def _h_python(c: _Cmd) -> None:
    args = c.args
    i = 0
    script: _Tok | None = None
    module: _Tok | None = None
    rest: list[_Tok] = []
    code: str | None = None
    stdin = False
    while i < len(args):
        t = args[i]
        v = t.value
        if v == "-m" and not t.quoted:
            if i + 1 < len(args):
                module = args[i + 1]
                rest = args[i + 2:]
            break
        if v.startswith("-m") and len(v) > 2 and not v.startswith("--") and not t.quoted:
            module = _Tok(v[2:])
            rest = args[i + 1:]
            break
        if v == "-c" and not t.quoted:
            code = args[i + 1].value if i + 1 < len(args) else ""
            break
        if v.startswith("-c") and len(v) > 2 and not v.startswith("--") and not t.quoted:
            code = v[2:]
            break
        if v in ("-W", "-X", "-Q", "--check-hash-based-pycs") and not t.quoted:
            i += 2
            continue
        if v == "-" and not t.quoted:
            stdin = True
            break
        if v.startswith("-") and not t.quoted:
            i += 1
            continue
        script = t
        break
    if code is not None:
        _scan_inline(c, code)
        return
    if module is not None:
        _python_module(c, module, rest)
        return
    if script is None and (stdin or c.seg.piped_in):
        if c.seg.piped_in or stdin:
            c.add(RiskKind.OUT_OF_SCOPE, R_PIPE_INTERPRETER)


def _python_module(c: _Cmd, module: _Tok, rest: list[_Tok]) -> None:
    mod = module.value.lower()
    if re.fullmatch(r"pip\d*(?:\.\d+)?", mod):
        c.nested_tokens([_Tok("pip")] + rest)
    elif mod == "ensurepip":
        c.add(RiskKind.INSTALL, R_INSTALL)
    elif mod in _DELEGATED_MODULES:
        c.nested_tokens([_Tok(mod)] + rest)
    elif mod == "http.server":
        bind = None
        for index, t in enumerate(rest):
            if t.value in ("-b", "--bind") and index + 1 < len(rest):
                bind = rest[index + 1].value
            elif t.value.startswith("--bind="):
                bind = t.value.split("=", 1)[1]
        if bind is None or not (bind.startswith("127.") or bind in ("::1", "localhost")):
            c.add(RiskKind.PUBLISH, R_EXPOSE)
    elif mod in ("smtpd", "aiosmtpd", "smtplib"):
        c.add(RiskKind.EXTERNAL_COMMUNICATION, R_MAIL)


def _h_script_interpreter(c: _Cmd) -> None:
    """node, ruby, perl, php, deno eval: código en línea y stdin."""
    flags = {"node": ("-e", "--eval", "-p", "--print"), "ruby": ("-e",), "perl": ("-e", "-E"),
             "php": ("-r",), "osascript": ("-e",)}.get(c.name, ("-e",))
    args = c.args
    for index, t in enumerate(args):
        if t.value in flags and not t.quoted:
            if index + 1 < len(args):
                _scan_inline(c, args[index + 1].value)
            return
        if t.value == "-" and not t.quoted:
            c.add(RiskKind.OUT_OF_SCOPE, R_PIPE_INTERPRETER)
            return
        if not t.value.startswith("-") or t.quoted:
            return  # script
    if c.seg.piped_in:
        c.add(RiskKind.OUT_OF_SCOPE, R_PIPE_INTERPRETER)


# Parámetros de powershell.exe/pwsh (True = llevan valor) y abreviaturas.
_PS_EXE_PARAMS: dict[str, bool] = {
    "psconsolefile": True, "version": True, "nologo": False, "noexit": False, "sta": False, "mta": False,
    "noprofile": False, "noninteractive": False, "inputformat": True, "outputformat": True,
    "windowstyle": True, "encodedcommand": True, "configurationname": True, "file": True,
    "executionpolicy": True, "command": True, "help": False, "workingdirectory": True,
    "settingsfile": True, "custompipename": True, "login": False, "interactive": False,
    "namedpipeservermode": False, "encodedarguments": True, "configurationfile": True,
}
_PS_EXE_SHORT = {
    "c": "command", "f": "file", "e": "encodedcommand", "ec": "encodedcommand", "enc": "encodedcommand",
    "ex": "executionpolicy", "ep": "executionpolicy", "exec": "executionpolicy", "w": "windowstyle",
    "win": "windowstyle", "v": "version", "o": "outputformat", "of": "outputformat", "i": "inputformat",
    "if": "inputformat", "wd": "workingdirectory", "l": "login", "nop": "noprofile", "noni": "noninteractive",
    "nol": "nologo", "noe": "noexit", "s": "sta", "m": "mta", "ea": "encodedarguments",
}


def _ps_exe_option(opt: str) -> str | None:
    if opt in _PS_EXE_SHORT:
        return _PS_EXE_SHORT[opt]
    if opt in _PS_EXE_PARAMS:
        return opt
    matches = [name for name in _PS_EXE_PARAMS if name.startswith(opt)]
    if any(name.startswith("encoded") for name in matches) and opt.startswith("en"):
        return "encodedcommand"
    if "command" in matches:
        return "command"  # ambiguo: se asume comando para clasificar su texto
    return matches[0] if len(matches) == 1 else None


def _h_powershell(c: _Cmd) -> None:
    args = c.args
    options: list[tuple[int, str | None]] = []
    for index, t in enumerate(args):
        v = t.value
        if not t.quoted and len(v) > 1 and v[0] in "-/":
            opt = _ps_exe_option(v.lstrip("-/").split(":", 1)[0].lower())
            if opt in ("encodedcommand", "encodedarguments"):
                c.add(RiskKind.OUT_OF_SCOPE, R_OBFUSCATED)
                return
            options.append((index, opt))
    payload: list[_Tok] | None = None
    script = False
    command_at = next((index for index, opt in options if opt == "command"), None)
    if command_at is not None:
        # -Command gana siempre: se clasifica todo lo que le sigue.
        payload = args[command_at + 1:]
    else:
        i = 0
        known = dict(options)
        while i < len(args):
            opt = known.get(i, "")
            if i in known:
                if opt == "file":
                    script = True
                    if i + 1 < len(args) and args[i + 1].value == "-":
                        payload = [args[i + 1]]
                    break
                i += 2 if opt and _PS_EXE_PARAMS.get(opt) else 1
                continue
            payload = args[i:]
            if c.name == "pwsh":
                script = True  # pwsh asume -File; se clasifica igual como comando
            break
    if payload is None:
        if not script and c.seg.piped_in:
            c.add(RiskKind.OUT_OF_SCOPE, R_PIPE_INTERPRETER)
        return
    if len(payload) == 1 and payload[0].value == "-" and not payload[0].quoted:
        c.add(RiskKind.OUT_OF_SCOPE, R_PIPE_INTERPRETER)
        return
    if any(t.dynamic for t in payload) and c.shell != "powershell":
        c.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
    if script and c.name == "pwsh" and len(payload) and re.search(r"\.ps1$", payload[0].value, re.I):
        return
    text = " ".join(t.value for t in payload)
    if text.strip():
        c.nested_text(text, "powershell")


def _h_cmd(c: _Cmd) -> None:
    args = c.args
    payload: list[_Tok] | None = None
    for index, t in enumerate(args):
        if t.quoted or not t.value.startswith("/"):
            break
        # Los modificadores pueden ir pegados: /s/c, /d/s/cdir, /v:on/c.
        parts = re.split(r"(?=/)", t.value)
        for position, part in enumerate(parts):
            low = part.lower()
            if low in ("/c", "/k", "/r") or re.match(r"^/[ckr][^:]", low):
                rest = part[2:] + "".join(parts[position + 1:])
                payload = ([_Tok(rest, rest)] if rest else []) + args[index + 1:]
                break
        if payload is not None:
            break
    if payload is None:
        if c.seg.piped_in:
            c.add(RiskKind.OUT_OF_SCOPE, R_PIPE_INTERPRETER)
        return
    variants = {" ".join(t.value for t in payload)}
    raw = " ".join(t.raw for t in payload).strip()
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        raw = raw[1:-1]
    variants.add(raw)
    for text in variants:
        if text.strip():
            c.nested_text(text, "cmd")


def _h_posix_shell(c: _Cmd) -> None:
    args = c.args
    for index, t in enumerate(args):
        v = t.value
        if v == "-c" and not t.quoted or (re.fullmatch(r"-[a-z]*c[a-z]*", v) and not t.quoted):
            if index + 1 < len(args):
                c.nested_text(args[index + 1].value, "posix")
            return
        if v.startswith("-") and not t.quoted:
            continue
        return  # script
    if c.seg.piped_in or not args:
        if c.seg.piped_in:
            c.add(RiskKind.OUT_OF_SCOPE, R_PIPE_INTERPRETER)


def _h_wsl(c: _Cmd) -> None:
    args = c.args
    i = 0
    mgmt_install = ("--install", "--update", "--import", "--import-in-place")
    mgmt = ("--unregister", "--shutdown", "--terminate", "-t", "--set-default", "-s", "--set-version",
            "--set-default-version", "--export", "--uninstall", "--mount", "--unmount", "--manage")
    reads = ("--list", "-l", "--status", "--version", "-v", "--help", "--list-online", "-o")
    while i < len(args):
        t = args[i]
        low = t.value.lower()
        if low in mgmt_install:
            c.add(RiskKind.INSTALL, R_INSTALL)
            c.add(RiskKind.SYSTEM, R_SYSTEM)
            return
        if low in mgmt:
            c.add(RiskKind.SYSTEM, R_SYSTEM)
            return
        if low in reads:
            return
        if low in ("-u", "--user"):
            if i + 1 < len(args) and args[i + 1].value.lower() == "root":
                c.add(RiskKind.ELEVATION, R_ELEVATION)
            i += 2
            continue
        if low in ("-d", "--distribution", "--distribution-id", "--cd"):
            i += 2
            continue
        if low in ("-e", "--exec"):
            rest = args[i + 1:]
            if rest:
                c.nested_tokens(rest, "posix")
            return
        if low == "--":
            rest = args[i + 1:]
            if rest:
                c.nested_text(" ".join(t2.value for t2 in rest), "posix")
            return
        if low.startswith("-") and not t.quoted:
            i += 1
            continue
        c.nested_text(" ".join(t2.value for t2 in args[i:]), "posix")
        return
    if c.seg.piped_in:
        c.add(RiskKind.OUT_OF_SCOPE, R_PIPE_INTERPRETER)


_RUNNABLE_TARGET = (".exe", ".com", ".bat", ".cmd", ".ps1", ".msi", ".msix", ".appx", ".py", ".js")


def _shell_open(c: _Cmd, target: _Tok) -> bool:
    """True si `target` se abriría por asociación (ShellExecute): una URL, un
    protocolo o un documento. Eso lo abre la aplicación predeterminada de
    el usuario (a menudo ya en marcha), fuera del Job y de las rutas de Manos."""
    value = target.value.strip()
    scheme = re.match(r"^([a-z][\w+.-]*):", value, re.I)
    if scheme and not re.match(r"^[a-z]:[\\/]", value, re.I):
        name = scheme.group(1).lower()
        if name == "mailto":
            c.add(RiskKind.EXTERNAL_COMMUNICATION, R_MAIL)
        elif name.startswith("ms-settings") or name in ("ms-availablenetworks", "ms-actioncenter"):
            c.add(RiskKind.SYSTEM, R_SYSTEM)
        else:
            c.add(RiskKind.OUT_OF_SCOPE, R_EXTERNAL_APP)
        return True
    ext = re.search(r"(\.[A-Za-z][A-Za-z0-9]{0,7})$", value)  # «python3.12» no es un documento
    if ext and ext.group(1).lower() not in _RUNNABLE_TARGET:
        c.add(RiskKind.OUT_OF_SCOPE, R_EXTERNAL_APP)
        return True
    return False


def _h_invoke_item(c: _Cmd) -> None:
    """Invoke-Item/ii abre por asociación; `explorer <url|archivo>` también:
    el explorador que ya corre en la sesión del usuario abre (o ejecuta) el
    archivo, fuera del Job. `explorer <carpeta>` solo muestra una carpeta."""
    if c.name == "explorer":
        for tok in c.args:
            is_scheme = re.match(r"^[a-z][\w+.-]*:", tok.value, re.I)
            if is_scheme and not re.match(r"^[a-z]:([\\/]|$)", tok.value, re.I):  # C:\ no es un protocolo
                _shell_open(c, tok)
            elif tok.dynamic:
                c.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
            elif not tok.value.startswith("/") and re.search(r"\.[A-Za-z][A-Za-z0-9]{0,7}$", tok.value.strip()):
                c.add(RiskKind.OUT_OF_SCOPE, R_EXTERNAL_APP)
        return
    c.add(RiskKind.OUT_OF_SCOPE, R_EXTERNAL_APP)


def _h_start_process(c: _Cmd) -> None:
    named, slots = _ps_split(c.args, ("filepath", "argumentlist", "verb", "workingdirectory",
                                      "redirectstandardinput", "redirectstandardoutput",
                                      "redirectstandarderror", "windowstyle", "environment"),
                             ("wait", "nonewwindow", "loaduserprofile", "usenewenvironment"))
    for tok in named.get("verb", []):
        verb = tok.value.lower().replace("`", "")
        if tok.dynamic:
            c.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
        elif verb in ("runas", "runasuser"):
            c.add(RiskKind.ELEVATION, R_ELEVATION)
    if "credential" in named:
        c.add(RiskKind.ELEVATION, R_ELEVATION)
    for key in ("redirectstandardoutput", "redirectstandarderror"):
        for tok in named.get(key, []):
            c.write_path(tok)
    for tok in named.get("redirectstandardinput", []):
        c.read_path(tok)
    for tok in named.get("workingdirectory", []):
        _check_cd_like(c, tok)
    fp = named.get("filepath") or (slots[0] if slots else [])
    al = named.get("argumentlist") or ([t for s in slots[1:] for t in s] if len(slots) > 1 else [])
    if not fp:
        return
    ftok = fp[0]
    if ftok.dynamic:
        c.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
        return
    arg_toks: list[_Tok] = []
    for t in al:
        if t.dynamic:
            arg_toks.append(t)
        elif any(ch in t.value for ch in ' \t"'):
            arg_toks.extend(_Tok(a) for a in split_windows_argv("x " + t.value)[1:])
        else:
            arg_toks.append(t)
    if _shell_open(c, ftok):
        return
    c.nested_tokens([ftok] + arg_toks, "none")


def _h_start_cmd(c: _Cmd) -> None:
    if c.shell == "powershell":
        _h_start_process(c)
        return
    args = list(c.args)
    if args and args[0].quoted:
        args = args[1:]  # título
    i = 0
    while i < len(args):
        low = args[i].value.lower()
        if low in ("/d", "/node", "/affinity"):
            i += 2
            continue
        if low.startswith("/") and not args[i].quoted:
            i += 1
            continue
        break
    rest = args[i:]
    if not rest or _shell_open(c, rest[0]):
        return
    c.nested_tokens(rest, c.shell)


def _h_elevate(c: _Cmd) -> None:
    c.add(RiskKind.ELEVATION, R_ELEVATION)
    args = c.args
    i = 0
    value_opts = {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-w", "-n", "-i", "--user", "--group",
                  "-a", "-c", "--chdir"}
    while i < len(args):
        t = args[i]
        v = t.value
        low = v.lower()
        if c.name == "runas":
            if low.startswith("/"):
                if low.startswith("/savecred"):
                    c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
                i += 1
                continue
            text = t.value
            c.nested_text(text, "none")
            return
        if c.name in ("psexec", "psexec64", "paexec"):
            if v.startswith("\\\\"):
                c.add(RiskKind.OUT_OF_SCOPE, R_REMOTE)
                i += 1
                continue
            if low == "-p":
                c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
                i += 2
                continue
            if low in ("-u", "-w", "-n", "-i", "-a"):
                i += 2
                continue
        if v.startswith("-") and not t.quoted:
            i += 2 if v in value_opts else 1
            continue
        rest = args[i:]
        if len(rest) == 1 and " " in rest[0].value:
            c.nested_text(rest[0].value, c.shell)
        else:
            c.nested_tokens(rest, "posix" if c.name in ("sudo", "doas", "pkexec") else c.shell)
        return


def _h_invoke_command(c: _Cmd) -> None:
    named, _ = _ps_split(c.args, ("computername", "cn", "session", "hostname", "vmname", "vmid",
                                  "containerid", "connectionuri", "sshconnection", "scriptblock",
                                  "filepath", "argumentlist", "configurationname", "port", "username"),
                         ("runasadministrator", "enablenetworkaccess", "hidecomputername"))
    remote = ("computername", "cn", "session", "hostname", "vmname", "vmid", "containerid",
              "connectionuri", "sshconnection")
    if any(k in named for k in remote):
        c.add(RiskKind.OUT_OF_SCOPE, R_REMOTE)
    if "runasadministrator" in named:
        c.add(RiskKind.ELEVATION, R_ELEVATION)
    for tok in named.get("scriptblock", []):
        if not tok.raw.lstrip().startswith("{") and tok.dynamic:
            c.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)


def _h_new_object(c: _Cmd) -> None:
    named, slots = _ps_split(c.args, ("typename", "comobject", "argumentlist", "property"), ("strict",))
    com = " ".join(t.value.lower() for t in named.get("comobject", []))
    if com:
        if "outlook" in com:
            c.add(RiskKind.EXTERNAL_COMMUNICATION, R_MAIL)
        c.add(RiskKind.OUT_OF_SCOPE, R_DOTNET)
        return
    types = named.get("typename") or (slots[0] if slots else [])
    for tok in types:
        t = tok.value.lower()
        if t.startswith("system."):
            t = t[7:]
        if tok.dynamic:
            c.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
        elif t.startswith("net.mail"):
            c.add(RiskKind.EXTERNAL_COMMUNICATION, R_MAIL)
        elif t.startswith(("net.", "diagnostics.process", "io.file", "io.stream", "io.directoryinfo",
                           "reflection", "runtime.", "management.automation", "security.",
                           "directoryservices", "management.")):
            c.add(RiskKind.OUT_OF_SCOPE, R_DOTNET)


def _h_foreach_object(c: _Cmd) -> None:
    named, slots = _ps_split(c.args, ("membername", "process", "begin", "end", "argumentlist", "inputobject",
                                      "remainingscripts", "throttlelimit", "parallel"))
    names = named.get("membername", []) + [t for s in slots for t in s if not t.raw.lstrip().startswith("{")]
    for tok in names:
        risk = _METHOD_RISKS.get(tok.value.lower())
        if risk is not None:
            c.add(*risk)


def _h_curl(c: _Cmd) -> None:
    """curl, wget, Invoke-WebRequest, Invoke-RestMethod (y los alias de PS)."""
    args = c.args
    method: str | None = None
    sends = False
    i = 0
    ps = c.shell == "powershell" or c.name in ("invoke-webrequest", "invoke-restmethod")
    while i < len(args):
        t = args[i]
        v = t.value
        low = v.lower()
        nxt = args[i + 1] if i + 1 < len(args) else None
        step = 1
        # curl (sensible a mayúsculas)
        if v in ("-X", "--request") and nxt is not None:
            method, step = nxt.value, 2
        elif v.startswith("-X") and len(v) > 2:
            method = v[2:]
        elif v.startswith("--request="):
            method = v.split("=", 1)[1]
        elif v in ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--data-ascii",
                   "--json", "-F", "--form", "--form-string", "-T", "--upload-file") and nxt is not None:
            sends, step = True, 2
            _upload_value(c, nxt.value, v in ("-T", "--upload-file"))
        elif re.match(r"^(?:-d|-F|-T).+", v) or re.match(r"^--(?:data[\w-]*|json|form[\w-]*|upload-file)=", v):
            sends = True
            _upload_value(c, re.sub(r"^(?:-[dFT]|--[\w-]+=)", "", v), v.startswith(("-T", "--upload-file")))
        elif v in ("-o", "--output", "--output-dir", "-D", "--dump-header", "-c", "--cookie-jar", "--trace",
                   "--trace-ascii", "--stderr", "--libcurl") and nxt is not None:
            c.write_path(nxt)
            step = 2
        elif v in ("-K", "--config"):
            c.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
            step = 2
        elif v in ("-u", "--user", "-U", "--proxy-user", "--oauth2-bearer", "-E", "--cert", "--key", "--pass",
                   "-b", "--cookie", "--netrc-file"):
            c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
            step = 2
        elif v in ("-n", "--netrc", "--netrc-optional"):
            c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        elif v in ("-H", "--header") and nxt is not None:
            if re.search(r"authorization|token|api[-_]?key|cookie|secret", nxt.value, re.I):
                c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
            step = 2
        # wget
        elif low.startswith(("--post-data", "--post-file", "--body-data", "--body-file")):
            sends = True
            if "=" in v:
                _upload_value(c, v.split("=", 1)[1], low.startswith(("--post-file", "--body-file")))
            elif nxt is not None:
                _upload_value(c, nxt.value, low.startswith(("--post-file", "--body-file")))
                step = 2
        elif low.startswith("--method="):
            method = v.split("=", 1)[1]
        elif low in ("--method",) and nxt is not None and not ps:
            method, step = nxt.value, 2
        elif v in ("-O", "--output-document", "-P", "--directory-prefix", "-a", "--append-output",
                   "--output-file") and nxt is not None and c.name in ("wget", "wget2"):
            c.write_path(nxt)
            step = 2
        elif low.startswith(("--output-document=", "--directory-prefix=")):
            c.write_path(_Tok(v.split("=", 1)[1]))
        elif low.startswith(("--user=", "--password", "--http-user", "--http-password", "--ask-password")):
            c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        elif low.startswith("--header=") and re.search(r"authorization|token|api[-_]?key|cookie", v, re.I):
            c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        # PowerShell (sin distinguir mayúsculas, por prefijo)
        elif ps and (p := _ps_param(t)) is not None:
            given, attached = p
            full = _resolve_param(given, ("method", "custommethod", "body", "infile", "form", "outfile",
                                          "credential", "usedefaultcredentials", "token", "authentication",
                                          "headers", "websession", "sessionvariable", "uri", "contenttype",
                                          "useragent", "proxy", "proxycredential", "timeoutsec",
                                          "maximumredirection", "usebasicparsing", "passthru",
                                          "skipcertificatecheck", "resume", "transferencoding"))
            value = _Tok(attached) if attached is not None else nxt
            if attached is None and full not in ("usedefaultcredentials", "usebasicparsing", "passthru",
                                                 "skipcertificatecheck", "resume"):
                step = 2
            if full in ("method", "custommethod") and value is not None:
                method = value.value
            elif full in ("body", "form"):
                sends = True
            elif full == "infile":
                sends = True
                if value is not None:
                    c.read_path(value)
            elif full == "outfile" and value is not None:
                c.write_path(value)
            elif full in ("credential", "usedefaultcredentials", "token", "authentication", "websession",
                          "proxycredential"):
                c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
            elif full == "headers" and value is not None and re.search(
                    r"authorization|token|api[-_]?key|cookie|secret", value.raw, re.I):
                c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        i += step
    if method is not None and method.strip("'\"").upper() not in ("GET", "HEAD", "OPTIONS", "DEFAULT"):
        sends = True
    if sends:
        c.add(RiskKind.PUBLISH, R_NET_SEND)


def _upload_value(c: _Cmd, value: str, is_file: bool) -> None:
    for part in re.split(r"[;&]", value):
        target = None
        if "@" in part:
            target = part.split("@", 1)[1]
        elif part.startswith("<"):
            target = part[1:]
        elif is_file:
            target = part
        if target:
            c.read_path(_Tok(target.split(";", 1)[0]))


_REMOTE_SPEC = re.compile(r"^(?:[^@\s/\\:]+@)?[^:/\\\s]{2,}:(?!\\)|^(?:scp|sftp|rsync)://|^[^\s/\\:]{2,}::")


def _h_scp(c: _Cmd) -> None:
    lows = c.lows()
    if any(v in ("-F", "-o", "-S", "-e", "--rsh") or v.startswith(("-o", "--rsh=", "-e")) and len(v) > 2
           for v in [t.value for t in c.args]):
        c.add(RiskKind.OUT_OF_SCOPE, R_DYNAMIC)
    if c.name == "rsync" and any(v.startswith(("--delete", "--remove-source-files")) for v in lows):
        c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
    pos = c.positionals(value_opts=("-P", "-i", "-l", "-c", "-J", "-F", "-o", "-S", "-e", "--rsh",
                                    "--port", "--exclude", "--include", "--filter", "-f", "--files-from"))
    if not pos:
        return
    remote = [bool(_REMOTE_SPEC.match(t.value)) for t in pos]
    if remote[-1]:
        c.add(RiskKind.PUBLISH, R_PUBLISH)
        for tok, is_remote in zip(pos[:-1], remote[:-1]):
            if not is_remote:
                c.read_path(tok)
    elif any(remote):
        c.write_path(pos[-1])


def _h_reg(c: _Cmd) -> None:
    pos = [t for t in c.args if not _is_switch(c, t)]
    sub = pos[0].value.lower() if pos else ""
    if sub in ("query", "compare", ""):
        return
    if sub == "export":
        if len(pos) > 2:
            c.write_path(pos[2])
        return
    if sub == "save":
        hive = pos[1].value.lower() if len(pos) > 1 else ""
        if re.search(r"\\(sam|security|system)$", hive):
            c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        if len(pos) > 2:
            c.write_path(pos[2])
    c.add(RiskKind.SYSTEM, R_REGISTRY)


def _h_sc(c: _Cmd) -> None:
    pos = [t for t in c.args if not t.value.startswith("\\\\")]
    sub = pos[0].value.lower() if pos else ""
    if sub in ("", "query", "queryex", "qc", "qdescription", "qfailure", "qfailureflag", "qsidtype",
               "qprivs", "qtriggerinfo", "qpreferrednode", "qmanagedaccount", "qprotection",
               "enumdepend", "getdisplayname", "getkeyname", "sdshow", "showsid", "quserservice"):
        return
    c.add(RiskKind.SYSTEM, R_SERVICES)


def _h_schtasks(c: _Cmd) -> None:
    lows = c.lows()
    if any(v in ("/create", "/delete", "/change", "/run", "/end") for v in lows):
        c.add(RiskKind.SYSTEM, R_SERVICES)
        for index, v in enumerate(lows):
            if v == "/ru" and index + 1 < len(lows) and lows[index + 1] in ("system", "nt authority\\system"):
                c.add(RiskKind.ELEVATION, R_ELEVATION)
            if v == "/rp":
                c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)


def _h_net(c: _Cmd) -> None:
    pos = [t for t in c.args if not t.value.startswith("/")]
    sub = pos[0].value.lower() if pos else ""
    if sub in ("", "view", "statistics", "stats", "helpmsg", "help"):
        return
    c.add(RiskKind.SYSTEM, R_SYSTEM)
    if sub == "use" and (len(pos) > 2 or any(t.value.lower().startswith("/user") for t in c.args)):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)


def _h_icacls(c: _Cmd) -> None:
    lows = c.lows()
    if c.name == "icacls":
        if any(v.startswith("/") and v not in ("/t", "/c", "/l", "/q", "/findsid", "/verify") for v in lows):
            c.add(RiskKind.PERMISSIONS, R_PERMISSIONS)
        return
    if c.name == "cacls":
        if any(v in ("/e", "/g", "/r", "/p", "/d") for v in lows):
            c.add(RiskKind.PERMISSIONS, R_PERMISSIONS)
        return
    if c.name == "attrib":
        if any(re.match(r"^[+-][rahsilxvpuob]$", v) for v in lows):
            c.add(RiskKind.PERMISSIONS, R_PERMISSIONS)


def _h_flagged_system(c: _Cmd) -> None:
    """Herramientas que solo cambian el sistema con ciertos modificadores."""
    lows = c.lows()
    table = {
        "ipconfig": ("/release", "/renew", "/flushdns", "/registerdns", "/release6", "/renew6", "/setclassid",
                     "/setclassid6"),
        "route": ("add", "delete", "change", "-f", "-p"),
        "arp": ("-d", "-s"),
        "w32tm": ("/config", "/resync", "/register", "/unregister"),
        "tzutil": ("/s",),
        "chkdsk": ("/f", "/r", "/x", "/b", "/spotfix", "/offlinescanandfix", "/scan"),
        "wevtutil": ("cl", "clear-log", "sl", "set-log", "im", "install-manifest", "um", "uninstall-manifest"),
        "crontab": ("-e", "-r", "-i"),
        "sysctl": ("-w",),
    }.get(c.name, ())
    if any(v in table for v in lows) or (c.name == "crontab" and c.positionals()):
        c.add(RiskKind.SYSTEM, R_SYSTEM)


def _h_cipher(c: _Cmd) -> None:
    lows = c.lows()
    if any(v.startswith("/w") for v in lows):
        c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
    if any(v in ("/e", "/d", "/r", "/k", "/u", "/x", "/adduser", "/removeuser", "/rekey", "/flushcache")
           or v.startswith(("/r:", "/x:", "/adduser")) for v in lows):
        c.add(RiskKind.PERMISSIONS, R_PERMISSIONS)


def _h_netsh(c: _Cmd) -> None:
    c.add(RiskKind.SYSTEM, R_SYSTEM)
    if "key=clear" in c.lows():
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)


def _h_certutil(c: _Cmd) -> None:
    lows = c.lows()
    if any(v.lstrip("-/") in ("urlcache", "verifyctl", "decode", "decodehex", "encode", "encodehex")
           for v in lows):
        c.add(RiskKind.OUT_OF_SCOPE, R_OBFUSCATED)
    if any(v.lstrip("-/") in ("exportpfx", "privatekey", "exportsst") for v in lows):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
    if any(v.lstrip("-/") in ("addstore", "delstore", "importpfx", "installcert", "setreg", "repairstore",
                              "delkey") for v in lows):
        c.add(RiskKind.SYSTEM, R_SYSTEM)


def _h_cloud(c: _Cmd) -> None:
    pos = [t.value.lower() for t in c.positionals(value_opts=(
        "--profile", "--region", "-g", "--resource-group", "--subscription", "--project", "-n", "--name",
        "--output", "-o", "--query", "--zone", "--account", "--configuration", "-l", "--location"))]
    name = c.name
    if name in ("az",) and (pos[:1] == ["login"] or "get-access-token" in pos or pos[:2] == ["account", "clear"]):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        return
    if name in ("aws",) and (pos[:1] == ["configure"] or pos[:1] == ["sts"] or "get-secret-value" in pos
                             or ("get-parameter" in pos and "--with-decryption" in c.lows())):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        return
    if name in ("gcloud",) and pos[:1] == ["auth"]:
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        return
    if name in ("gsutil",) and pos[:1] in (["cp"], ["mv"], ["rsync"], ["rm"], ["rb"], ["mb"], ["acl"]):
        c.add(RiskKind.PUBLISH, R_PUBLISH)
        return
    mut = re.compile(r"^(?:create|delete|update|put|set|deploy|remove|add|attach|detach|start|stop|restart|"
                     r"reboot|terminate|modify|invoke|run|apply|upload|sync|cp|mv|rm|rb|mb|publish|push|scale|"
                     r"patch|replace|rollout|enable|disable|import|restore|reset|purge|tag|untag|grant|revoke|"
                     r"send|execute|up|swap|assign|associate|register|deregister|attach-\S+|create-\S+|"
                     r"delete-\S+|update-\S+|put-\S+|set-\S+|start-\S+|stop-\S+|modify-\S+|run-\S+|send-\S+|"
                     r"invoke-\S+|terminate-\S+|remove-\S+|add-\S+|reboot-\S+|deploy-\S+|publish-\S+)$")
    if any(mut.match(p) for p in pos):
        c.add(RiskKind.PUBLISH, R_PUBLISH)


_K8S_READ = frozenset({"get", "describe", "logs", "top", "explain", "api-resources", "api-versions", "version",
                       "cluster-info", "auth", "diff", "wait", "events", "completion", "plugin"})


def _h_kubectl(c: _Cmd) -> None:
    pos = c.positionals(value_opts=("-n", "--namespace", "--context", "-o", "--output", "-l", "--selector",
                                    "--kubeconfig", "-c", "--container", "-f", "--filename"))
    sub = pos[0].value.lower() if pos else ""
    if sub in ("", *_K8S_READ) or (sub == "config" and len(pos) > 1 and pos[1].value.lower() in
                                   ("view", "get-contexts", "current-context")):
        return
    if sub in ("exec", "port-forward", "cp", "attach", "debug", "proxy"):
        c.add(RiskKind.OUT_OF_SCOPE, R_REMOTE)
        return
    c.add(RiskKind.PUBLISH, R_PUBLISH)


def _h_deploy_cli(c: _Cmd) -> None:
    """helm, terraform, pulumi, vercel, netlify, firebase, wrangler, fly, heroku, surge…"""
    pos = c.positionals(value_opts=("-n", "--namespace", "--context", "--project", "-p", "--site", "--app",
                                    "-a", "--scope", "--token", "--env", "-e", "--config", "-c"))
    sub = pos[0].value.lower() if pos else ""
    second = pos[1].value.lower() if len(pos) > 1 else ""
    lows = c.lows()
    if any(v in ("--token", "-t") or v.startswith("--token=") for v in lows):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
    reads = {"list", "ls", "status", "get", "show", "search", "template", "lint", "version", "--version",
             "-v", "history", "logs", "whoami", "help", "--help", "-h", "dev", "serve", "emulators",
             "emulators:start", "open", "inspect", "plan", "validate", "fmt", "output", "providers",
             "graph", "preview", "info", "doctor", "completion", "watch", "build"}
    if c.name in ("helm",) and sub == "repo" and second in ("add", "update"):
        c.add(RiskKind.INSTALL, R_INSTALL)
        return
    if c.name in ("terraform", "tofu") and sub == "init":
        c.add(RiskKind.INSTALL, R_INSTALL)
        return
    if sub in ("login", "logout", "auth", "token"):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
        return
    if sub in reads or (c.name in ("helm", "terraform", "tofu", "pulumi") and sub == "state" and second in ("list", "show")):
        return
    c.add(RiskKind.PUBLISH, R_PUBLISH)


def _h_docker(c: _Cmd) -> None:
    pos = c.positionals(value_opts=("-v", "--volume", "--mount", "-e", "--env", "--env-file", "-p", "--publish",
                                    "--name", "-w", "--workdir", "-f", "--file", "-t", "--tag", "--network",
                                    "-u", "--user", "--entrypoint", "--platform", "-H", "--host", "--context"))
    sub = pos[0].value.lower() if pos else ""
    second = pos[1].value.lower() if len(pos) > 1 else ""
    lows = c.lows()
    if sub == "push" or (sub in ("image", "manifest") and second == "push"):
        c.add(RiskKind.PUBLISH, R_PUBLISH)
    elif sub in ("login", "logout"):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)
    elif sub in ("rm", "rmi", "prune") or (sub in ("system", "volume", "container", "image", "network", "builder")
                                           and second in ("prune", "rm", "remove")):
        c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
    if "--privileged" in lows or "--pid=host" in lows or "--net=host" in lows:
        c.add(RiskKind.ELEVATION, R_ELEVATION)
    for index, t in enumerate(c.args):
        if t.value in ("-v", "--volume") and index + 1 < len(c.args):
            value = c.args[index + 1].value
            m = re.match(r"^([A-Za-z]:[\\/][^:]*|[\\/][^:]*|\.{1,2}[\\/]?[^:]*)(?::|$)", value)
            if m:
                c.write_path(_Tok(m.group(1)))


def _h_tar(c: _Cmd) -> None:
    for index, t in enumerate(c.args):
        v = t.value
        if v in ("-C", "--directory", "-f", "--file", "-o") and index + 1 < len(c.args):
            c.write_path(c.args[index + 1])
        elif v.startswith(("--directory=", "--file=")):
            c.write_path(_Tok(v.split("=", 1)[1]))
        elif c.name in ("7z", "7za", "7zr") and v.startswith("-o") and len(v) > 2:
            c.write_path(_Tok(v[2:]))
        elif not v.startswith("-"):
            c.read_path(t)
    if c.name in ("unzip",):
        for index, t in enumerate(c.args):
            if t.value == "-d" and index + 1 < len(c.args):
                c.write_path(c.args[index + 1])


def _h_dd(c: _Cmd) -> None:
    for t in c.args:
        if t.value.startswith("of="):
            c.write_path(_Tok(t.value[3:]))
            if t.value[3:].startswith("/dev/"):
                c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
        elif t.value.startswith("if="):
            c.read_path(_Tok(t.value[3:]))


def _h_sed(c: _Cmd) -> None:
    lows = c.lows()
    if any(v == "-i" or v.startswith(("-i", "--in-place")) for v in lows):
        for tok in c.positionals()[1:]:
            c.write_path(tok)
    else:
        for tok in c.positionals()[1:]:
            c.read_path(tok)


def _h_find(c: _Cmd) -> None:
    args = c.args
    lows = c.lows()
    if "-delete" in lows:
        c.add(RiskKind.PERMANENT_DELETE, R_DELETE)
    for index, v in enumerate(lows):
        if v in ("-exec", "-execdir", "-ok", "-okdir"):
            rest: list[_Tok] = []
            for t in args[index + 1:]:
                if t.value in (";", "\\;", "+"):
                    break
                rest.append(t)
            if rest:
                c.nested_tokens(rest, "posix")
    for t in args:
        if not t.value.startswith(("-", "/")):
            c.read_path(t)


def _h_xargs(c: _Cmd) -> None:
    args = c.args
    i = 0
    while i < len(args):
        v = args[i].value
        if v in ("-n", "-I", "-P", "-d", "-L", "-s", "-E", "-a", "--max-args", "--max-procs", "--delimiter",
                 "--arg-file", "--replace"):
            i += 2
            continue
        if v.startswith("-") and not args[i].quoted:
            i += 1
            continue
        break
    rest = args[i:]
    if rest:
        c.nested_tokens(rest, "posix")


def _h_wrapper(c: _Cmd) -> None:
    """nohup, time, nice, stdbuf, watch, timeout (POSIX), command, exec, builtin,
    y lanzadores de Windows (conhost, wt) que ejecutan lo que les sigue."""
    args = c.args
    if c.name == "timeout" and c.shell != "posix" and (not args or args[0].value.startswith("/")):
        return  # timeout de cmd: solo espera
    if c.name in ("conhost", "wt"):
        i = 0
        value_opts = {"--width", "--height", "--signal", "--server", "-w", "--window", "-p", "--profile",
                      "-d", "--startingDirectory", "--title", "--pos", "--size"}
        while i < len(args):
            v = args[i].value
            if v.startswith("-") and not args[i].quoted:
                i += 2 if v in value_opts else 1
                continue
            if c.name == "wt" and v.lower() in ("nt", "new-tab", "sp", "split-pane", "ft", "focus-tab"):
                i += 1
                continue
            break
        if i < len(args):
            c.nested_tokens(args[i:], "none")
        return
    i = 0
    value_opts = {"-n", "-s", "-k", "--signal", "--kill-after", "-o", "-e", "-i", "--interval", "-c"}
    while i < len(args):
        v = args[i].value
        if v.startswith("-") and not args[i].quoted:
            i += 2 if v in value_opts else 1
            continue
        break
    if c.name in ("timeout",) and i < len(args):
        i += 1  # la duración
    rest = args[i:]
    if rest:
        if c.name == "watch" and len(rest) == 1:
            c.nested_text(rest[0].value, "posix")
        else:
            c.nested_tokens(rest, "posix" if c.shell in ("posix", "none") else c.shell)


def _h_if_cmd(c: _Cmd) -> None:
    if c.shell != "cmd":
        return
    toks = c.args
    i = 0
    while i < len(toks) and toks[i].value.lower() in ("/i", "not"):
        i += 1
    if i < len(toks):
        k = toks[i].value.lower()
        if k in ("exist", "defined", "errorlevel", "cmdextversion"):
            i += 2
        elif "==" in toks[i].value and not toks[i].value.endswith("=="):
            i += 1
        elif i + 2 < len(toks) and toks[i + 1].value.lower() in ("==", "equ", "neq", "lss", "leq", "gtr", "geq"):
            i += 3
        elif toks[i].value.endswith("=="):
            i += 2
        else:
            i += 1
    part: list[_Tok] = []
    for t in toks[i:]:
        if t.value.lower() == "else" and not t.quoted:
            if part:
                c.nested_tokens(part)
            part = []
            continue
        part.append(t)
    if part:
        c.nested_tokens(part)


def _h_for_cmd(c: _Cmd) -> None:
    if c.shell != "cmd":
        return
    lows = c.lows()
    if "/f" in lows:
        for t in c.args:
            if t.op == "group":
                inner = t.value.strip()
                if inner[:1] in ("'", "`") and inner[-1:] == inner[:1]:
                    c.nested_text(inner[1:-1], "cmd")
    for index, v in enumerate(lows):
        if v == "do" and not c.args[index].quoted:
            rest = c.args[index + 1:]
            if rest:
                c.nested_tokens(rest)
            return


def _h_call(c: _Cmd) -> None:
    if not c.args or c.args[0].value.startswith(":"):
        return
    c.nested_tokens(c.args)


def _h_forfiles(c: _Cmd) -> None:
    for index, t in enumerate(c.args):
        if t.value.lower() == "/c" and index + 1 < len(c.args):
            c.nested_text(c.args[index + 1].value, "cmd")
        elif t.value.lower() == "/p" and index + 1 < len(c.args):
            c.read_path(c.args[index + 1])


def _h_ssh(c: _Cmd) -> None:
    lows = c.lows()
    if lows and all(v in ("-v", "-V", "--version", "-h", "--help") for v in lows):
        return
    c.add(RiskKind.OUT_OF_SCOPE, R_REMOTE)


def _h_fixed(risk: RiskKind, reason: str) -> Callable[[_Cmd], None]:
    def handler(c: _Cmd) -> None:
        c.add(risk, reason)
    return handler


def _h_printenv(c: _Cmd) -> None:
    names = c.positionals()
    if not names:
        c.add(RiskKind.CREDENTIALS, R_ENV_DUMP)
    elif any(is_secret_env_name(t.value) for t in names):
        c.add(RiskKind.CREDENTIALS, R_CREDENTIALS)


_PS_ALIASES: dict[str, str] = {
    "rm": "remove-item", "del": "remove-item", "erase": "remove-item", "rd": "remove-item",
    "rmdir": "remove-item", "ri": "remove-item", "cp": "copy-item", "copy": "copy-item", "cpi": "copy-item",
    "mv": "move-item", "move": "move-item", "mi": "move-item", "ren": "rename-item", "rni": "rename-item",
    "ni": "new-item", "md": "mkdir", "sc": "set-content", "ac": "add-content", "clc": "clear-content",
    "gc": "get-content", "cat": "get-content", "type": "get-content", "gci": "get-childitem",
    "ls": "get-childitem", "dir": "get-childitem", "gi": "get-item", "cd": "set-location",
    "chdir": "set-location", "sl": "set-location", "pushd": "push-location", "popd": "pop-location",
    "iex": "invoke-expression", "icm": "invoke-command", "iwr": "invoke-webrequest",
    "irm": "invoke-restmethod", "curl": "invoke-webrequest", "wget": "invoke-webrequest",
    "saps": "start-process", "start": "start-process", "spps": "stop-process", "kill": "stop-process",
    "sp": "set-itemproperty", "rp": "remove-itemproperty", "gp": "get-itemproperty", "cli": "clear-item",
    "clp": "clear-itemproperty", "si": "set-item", "echo": "write-output", "write": "write-output",
    "sls": "select-string", "tee": "tee-object", "epcsv": "export-csv", "sal": "set-alias",
    "nal": "new-alias", "ipal": "import-alias", "sv": "set-variable", "set": "set-variable",
    "nv": "new-variable", "sasv": "start-service", "spsv": "stop-service", "gsv": "get-service",
    "iwmi": "invoke-wmimethod", "swmi": "set-wmiinstance", "rwmi": "remove-wmiobject",
    "gwmi": "get-wmiobject", "gcb": "get-clipboard", "scb": "set-clipboard", "nsn": "new-pssession",
    "etsn": "enter-pssession", "sajb": "start-job", "ii": "invoke-item", "r": "invoke-history",
    "ihy": "invoke-history", "%": "foreach-object", "foreach": "foreach-object", "?": "where-object",
    "where": "where-object", "fhx": "format-hex", "ipcsv": "import-csv", "cpp": "copy-itemproperty",
    "mp": "move-itemproperty", "rnp": "rename-itemproperty", "gdr": "get-psdrive", "ndr": "new-psdrive",
    "rdr": "remove-psdrive", "rjb": "remove-job", "gjb": "get-job", "rcjb": "receive-job",
    "wjb": "wait-job", "spjb": "stop-job", "oh": "out-host", "ogv": "out-gridview",
}

_FIXED: dict[str, tuple[RiskKind, str]] = {}


def _fixed(risk: RiskKind, reason: str, *names: str) -> None:
    for name in names:
        _FIXED[name] = (risk, reason)


_fixed(RiskKind.PERMANENT_DELETE, R_DELETE, "rimraf", "shred", "sdelete", "sdelete64", "srm", "wipe",
       "clear-recyclebin", "format-volume", "format")
_fixed(RiskKind.SYSTEM, R_SYSTEM, "bcdedit", "bcdboot", "bootrec", "shutdown", "restart-computer",
       "stop-computer", "logoff", "rename-computer", "add-computer", "remove-computer", "setx",
       "set-executionpolicy", "diskpart", "powercfg", "set-mppreference", "add-mppreference",
       "remove-mppreference", "enable-windowsoptionalfeature", "disable-windowsoptionalfeature", "dism",
       "wmic", "invoke-wmimethod", "set-wmiinstance", "remove-wmiobject", "invoke-cimmethod",
       "set-ciminstance", "new-ciminstance", "remove-ciminstance", "vssadmin", "wbadmin", "fsutil",
       "mountvol", "clear-disk", "initialize-disk", "set-disk", "new-partition", "remove-partition",
       "resize-partition", "set-partition", "sfc", "pnputil", "devcon", "winrm", "enable-psremoting",
       "disable-psremoting", "gpupdate", "secedit", "auditpol", "clear-eventlog", "remove-eventlog",
       "limit-eventlog", "set-date", "set-timezone", "set-netfirewallprofile", "set-netfirewallrule",
       "new-netfirewallrule", "remove-netfirewallrule", "enable-netfirewallrule", "disable-netfirewallrule",
       "set-dnsclientserveraddress", "set-netipaddress", "new-netipaddress", "remove-netipaddress",
       "set-netadapter", "enable-netadapter", "disable-netadapter", "restart-netadapter", "regsvr32",
       "regini", "regedit", "subst", "control", "msconfig", "new-localuser", "set-localuser",
       "remove-localuser", "add-localgroupmember", "remove-localgroupmember", "new-smbshare",
       "set-smbshare", "remove-smbshare", "set-winuserlanguagelist", "set-culture", "set-winsystemlocale",
       "set-processmitigation", "add-windowscapability", "remove-windowscapability", "add-windowspackage",
       "remove-windowspackage", "systemctl", "service", "launchctl", "update-rc.d", "chkconfig", "modprobe",
       "insmod", "rmmod", "mount", "umount", "iptables", "ufw", "reboot", "poweroff", "halt", "init",
       "telinit", "useradd", "userdel", "usermod", "groupadd", "visudo", "manage-bde",
       "disable-computerrestore", "enable-computerrestore", "checkpoint-computer",
       "reagentc", "sdbinst", "mofcomp", "lodctr", "unlodctr")
_fixed(RiskKind.SYSTEM, R_SERVICES, "new-service", "set-service", "stop-service", "start-service",
       "restart-service", "suspend-service", "resume-service", "remove-service", "register-scheduledtask",
       "unregister-scheduledtask", "set-scheduledtask", "start-scheduledtask", "stop-scheduledtask",
       "enable-scheduledtask", "disable-scheduledtask", "at")
_fixed(RiskKind.SYSTEM, R_KILL, "taskkill", "tskill", "pskill", "pskill64", "stop-process", "pkill",
       "killall", "debug-process")
_fixed(RiskKind.PERMISSIONS, R_PERMISSIONS, "takeown", "xcacls", "chown", "chgrp", "set-acl", "unblock-file",
       "chmod", "setfacl", "chattr", "grant-smbshareaccess", "revoke-smbshareaccess", "block-smbshareaccess")
_fixed(RiskKind.CREDENTIALS, R_CREDENTIALS, "cmdkey", "vaultcmd", "get-credential", "convertto-securestring",
       "convertfrom-securestring", "get-storedcredential", "new-storedcredential", "remove-storedcredential",
       "mimikatz", "procdump", "procdump64", "ntdsutil", "ssh-keygen", "ssh-add", "ssh-agent", "get-secret",
       "get-secretinfo", "set-secret", "remove-secret", "unlock-secretstore", "keyring", "security",
       "export-pfxcertificate", "passwd", "pass", "gopass", "op", "bw", "lpass", "keepassxc-cli",
       "dpapi")
_fixed(RiskKind.CREDENTIALS, R_CLIPBOARD, "get-clipboard", "pbpaste", "xclip", "xsel", "wl-paste")
_fixed(RiskKind.EXTERNAL_COMMUNICATION, R_MAIL, "send-mailmessage", "mail", "mailx", "sendmail", "msmtp",
       "blat", "outlook", "swaks", "mutt", "msg", "thunderbird")
_fixed(RiskKind.PUBLISH, R_NET_SEND, "sftp", "ftp", "tftp", "nc", "ncat", "netcat", "socat", "telnet",
       "start-bitstransfer", "croc")
_fixed(RiskKind.PUBLISH, R_PUBLISH, "twine", "publish-module", "publish-script", "publish-psresource")
_fixed(RiskKind.OUT_OF_SCOPE, R_REMOTE, "enter-pssession", "new-pssession", "mstsc")
_fixed(RiskKind.OUT_OF_SCOPE, R_OBFUSCATED, "invoke-expression", "add-type", "set-alias", "new-alias",
       "import-alias", "mshta", "rundll32", "installutil", "regasm", "regsvcs", "msxsl", "cmstp",
       "odbcconf", "certoc", "invoke-history")
_fixed(RiskKind.OUT_OF_SCOPE, R_DYNAMIC, "bitsadmin")
_fixed(RiskKind.INSTALL, R_INSTALL, "msiexec", "install-module", "install-package", "install-script",
       "update-module", "update-script", "install-packageprovider", "uninstall-module", "uninstall-package",
       "uninstall-script", "install-psresource", "update-psresource", "uninstall-psresource", "save-module",
       "save-package", "save-psresource", "add-appxpackage", "remove-appxpackage",
       "add-appxprovisionedpackage", "register-psrepository", "set-psrepository", "register-packagesource",
       "install-windowsfeature", "uninstall-windowsfeature", "easy_install")

_HANDLERS: dict[str, Callable[[_Cmd], None]] = {name: _h_fixed(*value) for name, value in _FIXED.items()}


def _register(handler: Callable[[_Cmd], None], *names: str) -> None:
    for name in names:
        _HANDLERS[name] = handler


_register(_h_delete, "del", "erase", "rd", "rmdir", "rm", "remove-item", "unlink")
_register(_h_mutate, *_PS_MUTATORS.keys(), *_PLAIN_MUTATORS)
_register(_h_robocopy, "robocopy")
_register(_h_read, "type", "get-content", "more", "less", "head", "tail", "bat", "findstr", "select-string",
          "sort", "format-hex", "strings", "xxd", "od", "hexdump", "grep", "egrep", "fgrep", "rg", "ag", "ack",
          "awk", "gawk", "cut", "nl", "tac", "base64", "openssl", "iconv", "import-csv", "import-clixml",
          "get-filehash", "cat", "get-childitem", "dir", "ls", "get-item", "tree", "get-itemproperty",
          "certreq", "jq", "yq", "gpg")
_register(_h_cd, "cd", "chdir", "set-location", "pushd", "push-location")
_register(_h_popd, "popd", "pop-location")
_register(_h_set_cmd, "set")
_register(_h_env_posix, "env")
_register(_h_export_posix, "export")
_register(_h_declare, "declare", "typeset")
_register(_h_compgen, "compgen")
_register(_h_printenv, "printenv")
_register(_h_git, "git")
_register(_h_gh, "gh", "glab", "hub")
_register(_h_npm, "npm")
_register(_h_npx, "npx", "pnpx")
_register(_h_pnpm, "pnpm")
_register(_h_yarn, "yarn", "yarnpkg")
_register(_h_bun, "bun")
_register(_h_install_runner, "bunx", "uvx")
_register(_h_pip, "pip")
_register(_h_pipx, "pipx")
_register(_h_uv, "uv")
_register(_h_pymanager, "poetry", "pdm", "pipenv", "hatch", "flit", "conda", "mamba", "micromamba", "rye")
_register(_h_cargo, "cargo")
_register(_h_go, "go")
_register(_h_dotnet, "dotnet")
_register(_h_gem, "gem", "bundle", "bundler")
_register(_h_pkgmgr, "winget", "choco", "chocolatey", "scoop", "apt", "apt-get", "aptitude", "dnf", "yum",
          "pacman", "zypper", "apk", "brew", "snap", "flatpak", "port", "emerge", "pkg", "nix-env", "cinst",
          "cuninst")
_register(_h_deno, "deno")
_register(_h_python, "python", "py", "pythonw", "python3", "pypy", "pypy3")
_register(_h_script_interpreter, "node", "ruby", "perl", "php", "osascript", "lua", "tclsh")
_register(_h_powershell, "powershell", "pwsh", "powershell_ise")
_register(_h_cmd, "cmd")
_register(_h_posix_shell, "bash", "sh", "zsh", "dash", "ksh", "fish", "busybox", "git-bash", "tcsh", "csh")
_register(_h_wsl, "wsl", "wslg")
_register(_h_start_process, "start-process")
_register(_h_invoke_item, "invoke-item", "explorer")
_register(_h_start_cmd, "start")
_register(_h_elevate, "runas", "sudo", "gsudo", "psexec", "psexec64", "paexec", "doas", "pkexec", "elevate",
          "nircmd", "nircmdc")
_register(_h_invoke_command, "invoke-command", "start-job", "start-threadjob")
_register(_h_new_object, "new-object")
_register(_h_foreach_object, "foreach-object")
_register(_h_curl, "curl", "wget", "wget2", "invoke-webrequest", "invoke-restmethod")
_register(_h_scp, "scp", "rsync", "pscp")
_register(_h_reg, "reg")
_register(_h_sc, "sc")
_register(_h_schtasks, "schtasks")
_register(_h_net, "net", "net1")
_register(_h_icacls, "icacls", "cacls", "attrib")
_register(_h_flagged_system, "ipconfig", "route", "arp", "w32tm", "tzutil", "chkdsk", "wevtutil",
          "crontab", "sysctl")
_register(_h_netsh, "netsh")
_register(_h_cipher, "cipher")
_register(_h_certutil, "certutil")
_register(_h_cloud, "az", "aws", "gcloud", "gsutil", "doctl", "oci", "ibmcloud")
_register(_h_kubectl, "kubectl", "oc")
_register(_h_deploy_cli, "helm", "terraform", "tofu", "pulumi", "vercel", "netlify", "firebase", "wrangler",
          "fly", "flyctl", "heroku", "surge", "railway", "serverless", "amplify", "cdk", "sam")
_register(_h_docker, "docker", "podman", "nerdctl")
_register(_h_tar, "tar", "7z", "7za", "7zr", "unzip", "zip", "bsdtar")
_register(_h_dd, "dd")
_register(_h_sed, "sed", "gsed")
_register(_h_find, "find")
_register(_h_xargs, "xargs")
_register(_h_wrapper, "nohup", "time", "nice", "stdbuf", "watch", "timeout", "command", "exec", "builtin",
          "ionice", "strace", "caffeinate", "unbuffer", "chronic", "conhost", "wt")
_register(_h_fixed(RiskKind.OUT_OF_SCOPE, R_DYNAMIC), "pcalua", "scriptrunner", "syncappvpublishingserver",
          "mavinject", "hh", "presentationhost", "wlrmdr")
_register(_h_if_cmd, "if")
_register(_h_for_cmd, "for")
_register(_h_call, "call")
_register(_h_forfiles, "forfiles")
_register(_h_ssh, "ssh", "plink", "putty")
_register(_h_fixed(RiskKind.CREDENTIALS, R_CREDENTIALS), "ssh-copy-id")

_HANDLER_PATTERNS: tuple[tuple[re.Pattern[str], Callable[[_Cmd], None]], ...] = (
    (re.compile(r"python\d+(?:\.\d+)*w?|py\d+(?:\.\d+)*"), _h_python),
    (re.compile(r"pip\d+(?:\.\d+)*"), _h_pip),
    (re.compile(r"[a-z]:"), _h_drive_switch),
    (re.compile(r"node\d+"), _h_script_interpreter),
)


# --- API pública ------------------------------------------------------------


def classify_command(command: str, *, shell: Shell, workspace_roots: tuple[str, ...] = (),
                     cwd: str | None = None, protected_roots: tuple[str, ...] = ()) -> CommandVerdict:
    """Clasifica `command` para `shell`.

    - `workspace_roots`: espacios autorizados (donde se puede escribir).
    - `cwd` (opcional): directorio de trabajo real, absoluto. Con él, cada
      ruta relativa se resuelve contra `cwd` (y contra los `cd` del propio
      comando) antes de comprobar espacios y rutas protegidas. Sin él, una
      ruta relativa se da por buena si no escapa con `..`.
    - `protected_roots` (opcional): carpetas o archivos de Shoko que ningún
      comando debe tocar. PROTECTED si el comando trabaja dentro de ellas
      (`cwd`), las nombra como programa, argumento, valor de opción
      (`--x=…`), redirección o destino de `cd`, o las escribe literalmente en
      cualquier parte (código en línea, cadenas, `/mnt/<unidad>/…`). Una ruta
      que depende de una variable y PUEDE caer en ellas es OUT_OF_SCOPE (no
      verificable: decidel usuario).

    `risks` lista todos los riesgos encontrados, no solo el más grave."""
    if not isinstance(command, str):
        raise HandsError("invalid_args", "el comando debe ser texto")
    if shell not in ("powershell", "cmd", "none"):
        raise HandsError("invalid_args", "shell no reconocido")
    start: _Loc = ("rel", ())
    if isinstance(cwd, str) and cwd.strip():
        loc = _locate(cwd.strip(), ("unknown",))
        start = loc if loc is not None and loc[0] == "abs" else ("unknown",)
    ctx = _Ctx(_norm_roots(workspace_roots), _norm_roots(protected_roots), start)
    _check_protected(ctx, start)  # trabajar DENTRO de una carpeta de Shoko ya es tocarla
    text = command
    if "\x00" in text or _INVISIBLE.search(text):
        ctx.add(RiskKind.OUT_OF_SCOPE, R_OBFUSCATED)
        text = _INVISIBLE.sub("", text.replace("\x00", ""))
    _classify_text(ctx, text, shell, 0)
    _scan_protected_text(ctx, text[:_MAX_LEN])
    return ctx.verdict()


__all__ = [
    "CommandVerdict", "REASONS", "RISK_SEVERITY", "SECRET_ENV_MARKERS", "Shell", "classify_command",
    "is_secret_env_name", "split_windows_argv",
]
