"""Local, bounded TeX typography. No TeX process, browser or external resources.

Only generated SVG paths reach Qt. Per-document objects are synchronously
discarded with their text; there is no cache of conversations or formulas.
"""
from dataclasses import dataclass
import math
import re
import xml.etree.ElementTree as ET
from uuid import uuid4

from PySide6.QtCore import QByteArray, QSizeF
from PySide6.QtGui import QFontMetricsF, QPyTextObject, QTextCursor, QTextFormat
from PySide6.QtSvg import QSvgRenderer
import ziamath
from latex2mathml.symbols_parser import SYMBOLS
from latex2mathml.converter import convert

from asuna.interfaces.desktop.theme import TOKENS


# SVG1 is required by Qt; SVG2 may validate but omit its glyphs when painted.
ziamath.config.svg2 = False
OBJECT_TYPE = int(QTextFormat.ObjectTypes.UserObject) + 42
SOURCE = int(QTextFormat.Property.UserProperty) + 42
IDENTIFIER = SOURCE + 1
DISPLAY = SOURCE + 2
_BASE_SIZE = 24
_ENVS = 'matrix|bmatrix|pmatrix|vmatrix|Vmatrix|Bmatrix|cases|aligned|array|gathered'
_ENV = re.compile(r'\\(?:begin|end)\{([^}]+)\}')
_CODES = re.compile(r'(```[\s\S]*?```|~~~[\s\S]*?~~~|`+[^`\n]*`+)')
_BARE_ENV = (r'(?P<bare>\\begin\{(?P<env>'+_ENVS+r')\}'
             r'[\s\S]*?\\end\{(?P=env)\})')
_MATH = re.compile(r'(?P<block>\$\$(?P<btex>[\s\S]+?)\$\$)|'
                   r'(?P<bracket>\\\[(?P<qtex>[\s\S]+?)\\\])|'
                   r'(?P<inline>(?<![\\$])\$(?P<itex>[^$\n]+)\$)|'
                   r'(?P<paren>\\\((?P<ptex>[\s\S]+?)\\\))|'+_BARE_ENV)
_STRUCTURAL = set(('frac dfrac tfrac cfrac sqrt begin end left right middle '
                  'text textrm textnormal textbf textit mathrm mathbf mathit mathsf '
                  'mathtt mathcal mathbb mathfrak operatorname overline underline '
                  'hat widehat bar vec dot ddot tilde widetilde overbrace underbrace '
                  'overset underset stackrel binom dbinom tbinom limits nolimits '
                  'displaystyle textstyle scriptstyle scriptscriptstyle '
                  'quad qquad sin cos tan cot sec csc arcsin arccos arctan sinh cosh '
                  'tanh log ln exp lim min max det gcd mod bmod pmod hline').split())


@dataclass
class Equation:
    marker: str
    source: str
    tex: str
    display: bool
    svg: bytes | None = None


def _bounded(tex: str) -> bool:
    if not tex.strip() or len(tex) > 2048 or tex.count('&') > 64 or tex.count(r'\\') > 24:
        return False
    depth = 0
    for token in re.finditer(r'\\.|[{}]', tex):
        if token[0] == '{':
            depth += 1
        elif token[0] == '}':
            depth -= 1
        if depth < 0 or depth > 5:
            return False
    if depth or any(m[1] not in _ENVS.split('|') for m in _ENV.finditer(tex)):
        return False
    depth = 0
    for token in re.finditer(r'\\(left|right)(?![A-Za-z])', tex):
        depth += 1 if token[1] == 'left' else -1
        if depth < 0 or depth > 5:
            return False
    if depth:
        return False
    # Unknown commands stay visible. In particular no macros, input, styles,
    # font paths, URLs, images or arbitrary MathML/SVG are accepted from a turn.
    return all(m[0] in SYMBOLS or m[0][1:] in _STRUCTURAL
               for m in re.finditer(r'\\[A-Za-z]+', tex))


def _mathml(tex: str, display: bool):
    root = ET.fromstring(convert(tex, display='block' if display else 'inline'))
    pending = [(root, 1)]
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if count > 256 or depth > 10:
            raise ValueError('Math structure exceeds the local display budget')
        pending.extend((child, depth+1) for child in node)
    root.set('mathcolor', TOKENS['text_primary'])
    return root, count


def prepare_math(text: str) -> tuple[str, list[Equation]]:
    """Protect math before Markdown can eat matrix row separators and '_'."""
    parts = _CODES.split(text)
    equations = []
    budget = 8192
    structure_budget = 512
    prefix = 'SHOKOMATH' + uuid4().hex.upper()
    for index in range(0, len(parts), 2):
        part = parts[index]
        matches = list(_MATH.finditer(part))
        chunks = []
        position = 0
        current = 0
        while current < len(matches):
            match = matches[current]
            start, end = match.span()
            # Adjacent matrices form one equation, but never swallow intervening
            # prose or another paragraph. This also protects bare historical TeX.
            if match['bare']:
                while current+1 < len(matches) and matches[current+1]['bare'] and re.fullmatch(r'[ \t=+*×·−\-]*', part[end:matches[current+1].start()]):
                    current += 1
                    end = matches[current].end()
            original = part[start:end]
            tex = original if match['bare'] else next(match[name] for name in ('btex','qtex','itex','ptex') if match[name] is not None)
            bare_block = bool(match['bare'] and not part[part.rfind('\n',0,start)+1:start].strip()
                              and not part[end:part.find('\n',end) if '\n' in part[end:] else len(part)].strip())
            def replace():
                nonlocal budget, structure_budget
                # Dollars for money remain prose, not imaginary mathematical syntax.
                if match['inline'] and not re.search(r'[\\^=+*/_{}()]', tex) and not re.fullmatch(r'[A-Za-z]', tex.strip()):
                    return original
                if len(equations) >= 32 or len(tex) > budget:
                    return original
                budget -= len(tex)
                display = bool(match['block'] or match['bracket'] or bare_block)
                equation = Equation(prefix+str(len(equations)), original, tex, display)
                if _bounded(tex):
                    try:
                        # SVG1 uses xlink for Qt's renderer; only in-memory paths.
                        mathml, complexity = _mathml(tex, display)
                        if complexity > structure_budget:
                            raise ValueError('This turn exceeds the local display budget')
                        structure_budget -= complexity
                        rendered = ziamath.Math(mathml, size=_BASE_SIZE)
                        width, height = rendered.getsize()
                        if all(math.isfinite(v) and 0 < v < 4096 for v in (width, height)):
                            svg = rendered.svg().encode('utf-8')
                            root = ET.fromstring(svg)
                            nodes = list(root.iter())
                            safe = len(nodes) < 4000 and all(
                                node.tag.rsplit('}', 1)[-1] in {'svg','g','defs','symbol','path','use','rect','line','circle','ellipse','polygon','polyline'}
                                and all(not ('url(' in value.lower() or
                                    (key.rsplit('}',1)[-1] == 'href' and not value.startswith('#')))
                                    for key, value in node.attrib.items()) for node in nodes)
                            if len(svg) < 500_000 and safe:
                                equation.svg = svg
                    except Exception:
                        # Parser errors include its own Exception subclasses and
                        # malformed input assertions. This narrow boundary must
                        # never discard the rest of an otherwise readable turn.
                        pass  # The complete original stays readable and copyable.
                equations.append(equation)
                return '\n\n'+equation.marker+'\n\n' if display else equation.marker
            chunks.append(part[position:start])
            chunks.append(replace())
            position = end
            current += 1
        chunks.append(part[position:])
        parts[index] = ''.join(chunks)
    return ''.join(parts), equations


class MathObjects(QPyTextObject):
    def __init__(self, document):
        super().__init__(document)
        self.renderers: dict[int, QSvgRenderer] = {}

    def clear(self):
        # QSvgRenderer has no QObject parent: dropping these releases the paths
        # now, not when a later Qt DeferredDelete finally destroys the widget.
        self.renderers.clear()

    def intrinsicSize(self, document, position, fmt):  # noqa: N802
        renderer = self.renderers.get(fmt.property(IDENTIFIER))
        if renderer is None:
            return QSizeF(0, 0)
        box = renderer.viewBoxF().size()
        pixels = QFontMetricsF(document.defaultFont()).height() * .86
        scale = max(12, pixels) / _BASE_SIZE
        width, height = box.width()*scale, box.height()*scale
        available = document.textWidth() - 2*document.documentMargin() - 4
        if available > 0 and width > available:
            ratio = available / width
            width, height = available, height*ratio
        return QSizeF(width, height+4)

    def drawObject(self, painter, rect, document, position, fmt):  # noqa: N802
        renderer = self.renderers.get(fmt.property(IDENTIFIER))
        if renderer is not None:
            painter.save()
            renderer.render(painter, rect.adjusted(0, 2, 0, -2))
            painter.restore()


def install_math(document, equations: list[Equation]) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QTextCharFormat
    for equation in equations:
        cursor = document.find(equation.marker)
        if cursor.isNull():
            continue
        renderer = QSvgRenderer(QByteArray(equation.svg)) if equation.svg else None
        if renderer is None or not renderer.isValid():
            cursor.insertText(equation.source, QTextCharFormat())
            continue
        identifier = len(document.math_objects.renderers)
        document.math_objects.renderers[identifier] = renderer
        fmt = QTextCharFormat()
        fmt.setObjectType(OBJECT_TYPE)
        fmt.setProperty(SOURCE, equation.source)
        fmt.setProperty(IDENTIFIER, identifier)
        fmt.setProperty(DISPLAY, equation.display)
        fmt.setToolTip(equation.source)
        fmt.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignMiddle)
        cursor.insertText('\ufffc', fmt)
        if equation.display:
            block = cursor.blockFormat()
            block.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            block.setTopMargin(8)
            block.setBottomMargin(8)
            cursor.setBlockFormat(block)


def selection_text(document, start: int, end: int) -> str:
    """Ordinary visible text plus original TeX for each selected math object."""
    def piece(a, b):
        cursor = QTextCursor(document)
        cursor.setPosition(a)
        cursor.setPosition(b, QTextCursor.MoveMode.KeepAnchor)
        return cursor.selection().toPlainText()
    result = []
    position = start
    while position < end:
        found = document.find('\ufffc', position)
        if found.isNull() or found.selectionStart() >= end:
            break
        result.append(piece(position, found.selectionStart()))
        source = found.charFormat().property(SOURCE)
        result.append(source if isinstance(source, str) else '\ufffc')
        position = found.selectionEnd()
    result.append(piece(position, end))
    return ''.join(result)
