"""Math reaches the actual chat document, copy and layout; fictitious content."""
import pytest
from PySide6.QtGui import QTextCursor
from asuna.interfaces.desktop.views.conversation import CuerpoDeTurno

MATRIX = (r'\begin{bmatrix}2 & 3 \\ 4 & -1\end{bmatrix}'
          r'\begin{bmatrix}x \\ y\end{bmatrix} = '
          r'\begin{bmatrix}7 \\ 10\end{bmatrix}')


@pytest.mark.parametrize('source', [MATRIX, '$$'+MATRIX+'$$',
    r'La división: $\frac{x+1}{x-2}$.',
    r'\[x = \frac{-b\pm\sqrt{b^2-4ac}}{2a}\]',
])
def test_chat_draws_math_object_instead_of_raw_tex(qapp, source):
    body = CuerpoDeTurno(source, formato=True)
    assert body.text() == source
    assert body.document().toPlainText().count('\ufffc') == 1
    assert '\\begin' not in body.document().toPlainText()
    body.clear()


@pytest.mark.parametrize('source', [
    'Cuesta $50 o $60', '`'+MATRIX+'`',
    '```latex\n'+MATRIX+'\n```', r'$\input{private}$',
])
def test_non_math_and_unsupported_tex_stay_literal(qapp, source):
    body = CuerpoDeTurno(source, formato=True)
    assert '\ufffc' not in body.document().toPlainText()
    assert body.text() == source
    body.clear()


def test_user_message_remains_plain(qapp):
    body = CuerpoDeTurno(MATRIX)
    assert body.toPlainText() == MATRIX
    body.clear()


def test_copy_formula_is_tex_and_purge_clears_both_documents(qapp):
    source = 'Un ejemplo: $\\frac{x+1}{x-2}$ y nada más.'
    body = CuerpoDeTurno(source, formato=True)
    cursor = body.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    body.setTextCursor(cursor)
    assert body.createMimeDataFromSelection().formats() == ['text/plain']
    assert body.createMimeDataFromSelection().text() == source
    cursor = body.document().find('\ufffc')
    body.setTextCursor(cursor)
    assert body.createMimeDataFromSelection().text() == r'$\frac{x+1}{x-2}$'
    assert r'\frac' in body.accessibleDescription()
    for doc in (body.document(), body._medidor):
        assert doc.math_objects.renderers
    body.clear()
    assert body.text() == body.toPlainText() == body.accessibleDescription() == ''
    for doc in (body.document(), body._medidor):
        assert not doc.math_objects.renderers
        assert doc.toPlainText() == ''


def test_one_render_decision_feeds_painter_and_measurer(qapp, monkeypatch):
    import asuna.interfaces.desktop.views.chat_format as formatting
    real = formatting.prepare_math
    calls = []
    def measured(text):
        calls.append(text)
        return real(text)
    monkeypatch.setattr(formatting, 'prepare_math', measured)
    body = CuerpoDeTurno('\n\n'.join([MATRIX]*12), formato=True)
    assert len(calls) == 1
    assert body.document().toPlainText() == body._medidor.toPlainText()
    assert len(body.document().math_objects.renderers) == len(body._medidor.math_objects.renderers)
    body.clear()


@pytest.mark.parametrize('tex', [r'\input{private}', r'\fakecommand{x}',
    r'\color{url(https://example.invalid/p)}{x}', r'x\hspace{999999em}y',
    r'\begin{unknown}x\end{unknown}', r'\frac{1}{'*12+'x'+'}'*12,
    r'\left('*16+'x'+r'\right)'*16, r'\sqrt '*20+'x',
    r'\frac{x}', r'x_1_2', r'\begin{matrix}1&2', r'\left(x'])
def test_unknown_or_expensive_tex_is_visible_without_renderer(qapp, tex):
    body = CuerpoDeTurno('$$'+tex+'$$', formato=True)
    assert not body.document().math_objects.renderers
    assert tex in body.toPlainText()
    body.clear()


def test_qsvg_paints_matrix_glyphs_and_fits_narrow_document(qapp):
    from PySide6.QtCore import Qt, QRectF
    from PySide6.QtGui import QImage, QPainter
    body = CuerpoDeTurno(MATRIX, formato=True)
    document = body.document()
    from asuna.interfaces.desktop.views.chat_math import OBJECT_TYPE
    assert document.documentLayout().handlerForObject(OBJECT_TYPE) is not None
    cursor = document.find('\ufffc')
    handler = document.math_objects
    document.setTextWidth(120)
    size = handler.intrinsicSize(document, cursor.selectionStart(), cursor.charFormat())
    assert 0 < size.width() <= 120 and size.height() > 15
    image = QImage(300,100,QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    document.drawContents(painter,QRectF(0,0,300,100))
    painter.end()
    assert sum(image.pixelColor(x,y).alpha() > 0 for y in range(100) for x in range(300)) > 100
    body.clear()


def test_bare_matrix_never_consumes_following_explanation(qapp):
    text = '**Primero**\n\n'+MATRIX+'\n\nExplicación entre matrices.\n\n'+MATRIX+'\n\nFin.'
    body = CuerpoDeTurno(text, formato=True)
    assert 'Explicación entre matrices.' in body.toPlainText()
    assert 'Fin.' in body.toPlainText()
    assert body.toPlainText().count('\ufffc') == 2
    assert body.text() == text
    body.clear()


def test_floating_response_copies_and_clears_math(qapp):
    from asuna.interfaces.desktop.floating_avatar import ResponseText
    from asuna.interfaces.desktop.views.chat_format import DocumentoSeguro, poblar
    body = ResponseText()
    body.setDocument(DocumentoSeguro(body))
    poblar(body.document(), MATRIX, True)
    cursor = body.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    body.setTextCursor(cursor)
    assert MATRIX in body.createMimeDataFromSelection().text()
    body.clear()
    assert not body.document().math_objects.renderers
    assert body.toPlainText() == ''
