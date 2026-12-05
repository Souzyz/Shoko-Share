"""Presentación local: Markdown sin HTML/recursos y TeX dibujado, nunca eval.

Es un subconjunto de TeX: comandos no reconocidos quedan literales. El dato original
se conserva en CuerpoDeTurno; esta transformación solo afecta a su presentación.
"""
import re
from PySide6.QtGui import QTextDocument
from asuna.interfaces.desktop.views.chat_math import MathObjects, OBJECT_TYPE, prepare_math, install_math


class DocumentoSeguro(QTextDocument):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.math_objects = MathObjects(self)
        self.documentLayout().registerHandler(OBJECT_TYPE, self.math_objects)
        self.contentsChanged.connect(self._purge_empty_math)

    def _purge_empty_math(self):
        if self.isEmpty():
            self.math_objects.clear()

    def clear(self):
        self.math_objects.clear()
        super().clear()

    def loadResource(self, resource_type, name):  # noqa: N802
        # Ni el pintor ni su medidor pueden abrir archivos/red con texto del LLM.
        return None


_SUP = str.maketrans('0123456789+-=()ni', '⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ')
_MATH = re.compile(r'\$\$(.+?)\$\$|(?<![\\$])\$([^$\n]+)\$|\\\((.+?)\\\)|\\\[(.+?)\\\]', re.S)


def _formula(value: str) -> str:
    original = value
    # Unwrap known text/units before fractions so their inner braces do not
    # prevent an otherwise elementary fraction from rendering.
    value = re.sub(r'\\(?:text|mathrm)\{([a-zA-ZΩµ° /·-]+)\}', r'\1', value)
    for _ in range(8):
        new = re.sub(r'\\frac\{([^{}]+)\}\{([^{}]+)\}',
                     lambda m: f'({m[1]})/({m[2]})' if not m[2].isdigit()
                     else f'({m[1]})/{m[2]}', value)
        if new == value:
            break
        value = new
    value = re.sub(r'\\sqrt\{([^{}]+)\}', r'√(\1)', value)
    # Text labels/units only; no arbitrary command, nested markup or HTML.
    value = re.sub(r'\\[,; ]', ' ', value)
    value = value.replace(r'\!', '')
    for command, symbol in ((r'\cdot', '·'), (r'\times', '×'), (r'\div', '÷'),
                            (r'\leq', '≤'), (r'\geq', '≥'), (r'\neq', '≠'),
                            (r'\Omega', 'Ω'), (r'\mu', 'µ')):
        value = re.sub(re.escape(command) + r'(?![a-zA-Z])', lambda _: symbol, value)
    value = re.sub(r'\^(?:\{([0-9+\-=()ni]+)\}|([0-9ni]))',
                   lambda m: (m[1] or m[2]).translate(_SUP), value)
    # No mutilar fórmulas fuera del pequeño vocabulario soportado.
    if '\\' in value or '{' in value or '}' in value:
        return original
    return value


def markdown_legible(text: str) -> str:
    # No se tocan bloques de código ni inline-code: son datos literales.
    parts = re.split(r'(```[\s\S]*?```|`[^`\n]*`)', text)
    for index in range(0, len(parts), 2):
        def replace(match):
            formula = next(group for group in match.groups() if group is not None)
            if not re.search(r'[\\^=+*/_{}()]', formula) and not re.fullmatch(r'[a-zA-Z]', formula.strip()):
                return match[0]  # un importe ($50) no es una fórmula
            converted = _formula(formula)
            # Proteger operadores de Markdown, sin HTML ni caracteres invisibles.
            return converted.replace('*', r'\*').replace('_', r'\_')
        parts[index] = _MATH.sub(replace, parts[index])
    return ''.join(parts)


def poblar(document: QTextDocument, text: str, formato: bool, *, presentation=None):
    if isinstance(document, DocumentoSeguro):
        document.math_objects.clear()
    if formato:
        prepared, equations = presentation if presentation is not None else prepare_math(text)
        document.setMarkdown(prepared,
            QTextDocument.MarkdownFeature.MarkdownDialectGitHub |
            QTextDocument.MarkdownFeature.MarkdownNoHTML)
        if isinstance(document, DocumentoSeguro):
            install_math(document, equations)
        else:
            # Compatibility for callers without an object handler.
            document.setMarkdown(markdown_legible(text),
                QTextDocument.MarkdownFeature.MarkdownDialectGitHub |
                QTextDocument.MarkdownFeature.MarkdownNoHTML)
        return prepared, equations
    else:
        document.setPlainText(text)
        return None
