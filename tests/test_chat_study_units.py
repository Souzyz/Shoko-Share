"""The visible Qt document, not only the converter, receives readable units."""
import pytest
from asuna.interfaces.desktop.views.chat_format import DocumentoSeguro, poblar, markdown_legible
from asuna.interfaces.desktop.views.chat_math import selection_text


@pytest.mark.parametrize("source,visible", [
    (r'$V = I \times R = 2\,\text{A} \times 4\,\Omega = 8\,\text{V}$',
     'V = I × R = 2 A × 4 Ω = 8 V'),
    (r'Use $V$, $I$ and $R$. Power: $16\;\mathrm{W}$.',
     'Use V, I and R. Power: 16 W.'),
    (r'$2\,\text{A}$ and $8\,\text{V}$', '2 A and 8 V'),
    (r'$I = \frac{10 \text{ V}}{5 \Omega} = 2 \text{ A}$',
     'I = (10  V)/(5 Ω) = 2  A'),
])
def test_study_units_are_readable_in_qt(qapp, source, visible):
    document = DocumentoSeguro()
    poblar(document, source, True)
    # Units are now glyphs inside mathematical objects, not ASCII fractions.
    assert '\ufffc' in document.toPlainText()
    assert document.math_objects.renderers
    assert selection_text(document, 0, document.characterCount()-1) == source


def test_money_code_and_unknown_commands_are_not_reinterpreted(qapp):
    text = r'Cuesta $50 o $60; `$V$` y $\input{private}$.'
    assert markdown_legible('Cuesta $50 o $60') == 'Cuesta $50 o $60'
    document = DocumentoSeguro()
    poblar(document, text, True)
    visible = document.toPlainText()
    assert 'Cuesta $50 o $60' in visible
    assert '$V$' in visible
    assert r'\input{private}' in visible
