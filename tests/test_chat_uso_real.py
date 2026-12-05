"""Correcciones solicitadas al probar Shoko: contenido ficticio, sin red."""
import pytest
from asuna.core.scope_guard import ScopeGuard, ScopeCategory
from asuna.interfaces.desktop.views.conversation import CuerpoDeTurno
from PySide6.QtGui import QTextCursor


@pytest.mark.parametrize('text', [
    'Resuelve una ecuación de segundo grado', 'Calcula estos ejercicios',
    'Ayúdame con mi tarea de binomios', 'Quiero un plan de estudios',
    'Explícame (a+b)^2 con un ejemplo',
])
def test_estudiar_no_es_un_entregable_bloqueado(text):
    assert ScopeGuard().classify(text).category == ScopeCategory.ALLOWED_PERSONAL


def test_formato_asistente_sin_cambiar_fuente(qapp):
    source = r'**Binomio:** $(a+b)^2$ y $\frac{x^2-x}{3}$'
    body = CuerpoDeTurno(source, formato=True)
    assert body.text() == source
    visible = body.representacion_pintada()
    assert '**' not in visible and '$' not in visible and '\\frac' not in visible
    # The requested typesetting replaces the old single-line approximation.
    assert visible == 'Binomio: \ufffc y \ufffc'
    assert len(body.document().math_objects.renderers) == 2
    cursor = body.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    body.setTextCursor(cursor)
    assert body.createMimeDataFromSelection().formats() == ['text/plain']
    assert body.createMimeDataFromSelection().text() == r'Binomio: $(a+b)^2$ y $\frac{x^2-x}{3}$'
    body.clear()
    assert body.text() == body.representacion_pintada() == ''
    assert body._medidor.toPlainText() == ''


def test_texto_del_usuario_no_se_interpreta(qapp):
    source = '**literal** $50 <script>hola</script>'
    assert CuerpoDeTurno(source).text() == source
    assert CuerpoDeTurno(source).representacion_pintada() == source


def test_documento_no_carga_recursos(qapp):
    from PySide6.QtCore import QUrl
    body = CuerpoDeTurno('![privado](file:///C:/secreto.png)', formato=True)
    assert body.document().loadResource(2, QUrl('file:///C:/secreto.png')) is None
    assert body._medidor.loadResource(2, QUrl('https://example.org/a.png')) is None


@pytest.mark.parametrize('text', ['Escribe código para resolver una ecuación',
                                  'Programa una calculadora en Python'])
def test_estudio_no_abre_programacion(text):
    assert ScopeGuard().classify(text).category == ScopeCategory.WORK_DELIVERABLE


@pytest.mark.parametrize('value', [True, False, None])
def test_avatar_es_un_hecho_tipado_del_contexto(value):
    from asuna.core.capabilities.render import capacidades_del_turno, bloque_de_capacidades
    cap = capacidades_del_turno(recordatorios=None, memoria=None,
                               herramientas_declaradas=(), avatar_integrado=value)
    text = bloque_de_capacidades(cap).texto
    # el usuario pidió autorreferencia, no hablar de su imagen como otra compañía.
    # Conservamos la condición exacta: solo el hecho True afirma visibilidad.
    assert ('el usuario puede verte' in text) is (value is True)
    assert cap.herramientas_declaradas == ()


def test_avatar_rechaza_texto_como_capacidad():
    from asuna.core.capabilities.render import capacidades_del_turno
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        capacidades_del_turno(recordatorios=None, memoria=None,
                            herramientas_declaradas=(), avatar_integrado='puedo ver todo')


def test_negrita_real_y_html_no_activo(qapp):
    body = CuerpoDeTurno('**Hola** <b>literal</b>', formato=True)
    cursor = QTextCursor(body.document()); cursor.setPosition(2)
    assert cursor.charFormat().fontWeight() >= 600
    assert '<b>' in body.representacion_pintada()


def test_formulas_limites_y_codigo_literal():
    from asuna.interfaces.desktop.views.chat_format import markdown_legible
    assert markdown_legible('Cuesta $50 o $60') == 'Cuesta $50 o $60'
    assert markdown_legible('`$x^2$`') == '`$x^2$`'
    assert markdown_legible(r'$\frac{x}{0}$') == '(x)/0'  # no evalúa
    assert markdown_legible(r'$\sum_{i=1}^n x$') == r'\sum\_{i=1}^n x'


def test_cabecera_estrecha_separa_navegacion_sin_recortar(qtbot):
    from asuna.interfaces.desktop.views.conversation import ConversationView
    view = ConversationView(); qtbot.addWidget(view)
    view.resize(900, 650); view.show()
    view._toggle.show()
    margin = view._header.layout().contentsMargins()
    width = (view._ancho_pedido(view._titulo) + view._ancho_pedido(view._ember)
             + view._fila_titulo.spacing() + margin.left() + margin.right() + 2)
    view._header.setFixedWidth(width)
    view._reflow_cabecera()
    qtbot.waitUntil(lambda: view._titulo.width() >= view._ancho_pedido(view._titulo))
    assert view._fila_navegacion.indexOf(view._toggle) >= 0
    view._header.setFixedWidth(1200); view._reflow_cabecera()
    assert view._fila_titulo.indexOf(view._toggle) >= 0
