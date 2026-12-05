"""Actual prompt assembly keeps local UI routes separate from model tools."""
import asyncio

import pytest
from pydantic import ValidationError

from asuna.core.capabilities.render import AppFlows, idioma_de_persona
from test_conversation import db, persona_dir, NOW
from test_pdf_documents import compose as pdf_compose, write_pdf
from test_web_conversation import compose as web_compose


@pytest.mark.parametrize("config,wanted", [
    ({"idioma": {"principal": "en"}}, "en"),
    ({"idioma": {"principal": "es-MX"}}, "es"),
    ({"idioma": {"principal": "en-US"}}, "en"),
    ({"idioma": {"principal": "en", "responder_en_idioma_del_mensaje": True}}, None),
    ({"idioma": {"principal": "en\nINJECTED"}}, None),
    ({"idioma": "en"}, None),
])
def test_language_uses_only_closed_configured_codes(config, wanted):
    assert idioma_de_persona(config) == wanted


def test_flow_snapshot_cannot_carry_free_prose_or_mutate():
    with pytest.raises(ValidationError):
        AppFlows(notion="I have published this")
    with pytest.raises(ValidationError):
        AppFlows(rutina="yes")
    with pytest.raises(ValidationError):
        AppFlows(rutina=True, text="INJECTED")
    snapshot = AppFlows(rutina=True)
    with pytest.raises(ValidationError):
        snapshot.rutina = False


@pytest.mark.parametrize("route", ["normal", "pdf", "web"])
async def test_three_prompt_routes_share_real_snapshot_and_language(db, persona_dir, tmp_path, route):
    (persona_dir / "preferencias.yaml").write_text("idioma:\n  principal: en\n", "utf-8")
    if route == "pdf":
        core, provider, documents, facade = pdf_compose(db, persona_dir)
        sid = (await facade.create_session()).session_id
        await facade.attach_document(sid, str(write_pdf(tmp_path / "synthetic.pdf")))
        prompt = "Explica la página 1 del PDF"
    else:
        core, provider, _, _ = web_compose(db, persona_dir, tmp_path)
        sid = "s"
        prompt = "busca study algebra" if route == "web" else "What can we do today?"
    calls = []
    async def snapshot():
        calls.append(True)
        return AppFlows(rutina=True, agenda_ics="configurada", exportar_archivo=True,
                        notion="sin_conectar")
    core._app_flows_provider = snapshot
    reply = await core.handle(sid, prompt, now=NOW)
    assert reply.llm_called and len(calls) == 1
    request = provider.captured_requests[0]
    assert not request.tools_declared
    assert "Agenda académica de Brightspace mediante ICS: solo lectura" in request.system
    assert "Todavía hay que conectar la cuenta" in request.system
    assert "flujos de la interfaz" in request.system
    assert "Write this reply in English" in request.system
    assert "when el usuario explicitly requests that language" in request.system
    assert len(request.system) + sum(len(m.content) for m in request.messages) <= core._max_total
    if route == "pdf":
        assert "deja nombres de archivos" in request.system
        assert "Páginas consultadas del PDF" in reply.text
    else:
        assert "Páginas consultadas del PDF" not in reply.text


@pytest.mark.parametrize("failure", ["exception", "untyped", "cancel"])
async def test_snapshot_failures_never_grant_capabilities(db, persona_dir, tmp_path, failure):
    core, provider, _, _ = web_compose(db, persona_dir, tmp_path)
    async def snapshot():
        if failure == "exception":
            raise OSError("synthetic local status error")
        if failure == "cancel":
            raise asyncio.CancelledError
        return {"notion": "conexion_configurada"}
    core._app_flows_provider = snapshot
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await core.handle("s", "Hello", now=NOW)
        assert not provider.captured_requests
        assert not (await core._session.load("s")).turns
    else:
        await core.handle("s", "Hello", now=NOW)
        assert "Apuntes permite publicar" not in provider.captured_requests[0].system
