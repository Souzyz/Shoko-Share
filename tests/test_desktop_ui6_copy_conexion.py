"""Una avería de conexión no demuestra que falte internet o que esté apagado."""
import pytest
from PySide6.QtWidgets import QLabel

from asuna.interfaces.desktop import fake_facade
from asuna.interfaces.desktop.views.conversation import ConversationView
from asuna.llm.providers.base import LLMConnectionError
from test_presentation_facade import FakeConversation, make

TEXTO = "No puedo conectar con el proveedor; ahora mismo no puedo conversar."


@pytest.mark.parametrize("provider", ["local", "openai"])
async def test_error_de_conexion_no_inventa_la_causa(tmp_path, provider):
    conv = FakeConversation(exc=LLMConnectionError("CAUSA_INTERNA_FICTICIA"))
    db, facade, *_ = await make(tmp_path, provider_name=provider, conversation=conv)
    try:
        reply = await facade.send_message("sesion-ficticia", "hola")
        assert reply.texto == TEXTO
        assert reply.provider == "core" and reply.persistida is False
        assert conv.calls == 1
        assert (await facade.get_status()).proveedor.disponibilidad == "sin_conexion"
    finally:
        await db.close()


def test_banner_no_presupone_acceso_a_internet(qtbot):
    view = ConversationView()
    qtbot.addWidget(view)
    view.render(fake_facade.conversation_offline())
    textos = [label.text() for label in view.findChildren(QLabel)]
    assert textos.count(TEXTO) == 1
    assert not any("sin internet" in t for t in textos)
