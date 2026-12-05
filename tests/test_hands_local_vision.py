"""El chat remoto compone visión local real; nunca recibe los píxeles."""
import json
import os
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.fernet import Fernet
from PIL import Image

from asuna.app import build_app
from asuna.config.settings import AsunaSettings
from asuna.llm.providers.fake import FakeProvider
from asuna.security.secrets import MasterKey
from asuna.storage.repos.usage_costs import UsageCostsRepo
from asuna.storage.timefmt import utc_now
from test_hands_conversation import wait_done

pytestmark = pytest.mark.skipif(os.name != "nt", reason="composición Windows")


class RemoteChat(FakeProvider):
    @property
    def name(self):
        return "openai"


@pytest.mark.parametrize("available", [True, False])
async def test_remote_chat_reads_an_image_only_through_lazy_local_vision(tmp_path, monkeypatch, available):
    requests, clients = [], []
    def handler(request):
        assert request.url.host == "127.0.0.1" and request.url.path == "/api/chat"
        body = json.loads(request.content)
        requests.append(body)
        assert body["messages"][1]["images"] and "untrusted data" in body["messages"][0]["content"]
        if not available:
            raise httpx.ConnectError("fixture offline", request=request)
        return httpx.Response(200, json={"model": body["model"], "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": '{"description":"Un rectángulo azul ficticio."}'},
            "prompt_eval_count": 40, "eval_count": 12})
    real_client = httpx.AsyncClient
    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        result = real_client(**kwargs, transport=httpx.MockTransport(handler))
        clients.append(result)
        return result
    monkeypatch.setattr(httpx, "AsyncClient", client)
    settings = AsunaSettings(_env_file=None, llm={"provider": "fake"},
        paths={"data_dir": tmp_path / "runtime"}, web={"enabled": False},
        memory_functional={"semantic_enabled": False})
    provider = RemoteChat(capture_requests=True)
    app = await build_app(settings, provider=provider, master_key=MasterKey(Fernet.generate_key()))
    file = tmp_path / "azul.png"
    Image.new("RGB", (100, 70), "blue").save(file)
    try:
        assert app.hands_service.ports.local_vision is not None and not clients
        proposal = await app.conversation.handle("s1", f'Mira la imagen "{file}"')
        assert proposal.hands_task_id and not clients
        await app.conversation.handle("s1", "sí")
        result = await wait_done(app.hands_service, proposal.hands_task_id)
        assert (result.state.value == "completed") is available, result.report
        assert len(requests) == 1 and provider.call_count == 0
        assert not any(message.images for request in provider.captured_requests for message in request.messages)
        rows = await UsageCostsRepo(app.db).list_day(utc_now().astimezone(ZoneInfo(settings.timezone)).date().isoformat())
        local_rows = [row for row in rows if row.provider == "local"]
        assert len(local_rows) == (1 if available else 0)
        if available:
            assert "rectángulo azul" in result.report and local_rows[0].cost_mxn == 0
        else:
            assert "rectángulo azul" not in result.report
    finally:
        await app.close()
    assert clients and all(client.is_closed for client in clients)


async def test_disabling_vision_keeps_remote_chat_without_any_image_adapter(tmp_path):
    settings = AsunaSettings(_env_file=None, llm={"provider": "fake"}, hands={"vision": False},
        paths={"data_dir": tmp_path / "runtime"}, memory_functional={"semantic_enabled": False})
    app = await build_app(settings, provider=RemoteChat(), master_key=MasterKey(Fernet.generate_key()))
    try:
        assert app.hands_service.ports.local_vision is None
        assert app.hands_service.ports.describe_vision is None and app.hands_service.ports.vision is None
    finally:
        await app.close()
