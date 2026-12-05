"""Agents integration contract tests, using real curl with a loopback HTTP server."""

from contextlib import contextmanager
import importlib.util
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import queue
import threading

import pytest


MODULE_PATH = Path(__file__).resolve().parents[1] / "integrations/shoko_agents/shoko.py"
spec = importlib.util.spec_from_file_location("shoko_agents_client", MODULE_PATH)
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)
FAKE_KEY = "test-only-credential-not-a-real-key"


@contextmanager
def server_for(router):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def respond(self, status, value):
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("x-request-id", "req_test")
            self.end_headers()
            self.wfile.write(data)

        def dispatch(self):
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else None
            requests.append((self.command, self.path, dict(self.headers), body))
            router(self, body)

        do_GET = dispatch
        do_POST = dispatch
        do_DELETE = dispatch

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield client.CurlAPI(FAKE_KEY, timeout=10, base_url=f"http://127.0.0.1:{server.server_port}/v1"), requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def event(kind, **fields):
    return {"type": client.PREFIX + kind, **fields}


def test_real_curl_creates_reusable_agent_then_session_and_handles_tool(tmp_path, capsys):
    stream_ready = threading.Event()
    pending = []
    events = queue.Queue()
    results = []

    def router(handler, body):
        if handler.path == "/v1/agents":
            assert body["name"] == "Shoko"
            assert body["model"] == "gpt-5.6-terra"
            assert body["reasoning"] == {"effort": "medium", "summary": "auto"}
            handler.respond(200, {"id": "agent_returned"})
        elif handler.path == "/v1/agents/sessions":
            assert body["agent_id"] == "agent_returned"
            assert body["environment"]["type"] == "openai_hosted"
            handler.respond(200, {"id": "sess_returned"})
        elif handler.path.endswith("/events?stream=true"):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.flush()
            stream_ready.set()
            while True:
                item = events.get(timeout=8)
                handler.wfile.write(("data: " + json.dumps(item) + "\r\n\r\n").encode())
                handler.wfile.flush()
                if item["type"].endswith("turn.completed") and not item.get("turn", {}).get("subagent_id"):
                    break
            handler.close_connection = True
        elif handler.path.endswith("/events"):
            assert stream_ready.is_set(), "Input sent before stream subscription"
            incoming = body["events"][0]
            if incoming["type"].endswith("input.message"):
                assert incoming["input"][0]["content"][0]["text"] == "Hola, Shoko"
                pending.append({"type": "function_call", "turn_id": "turn_1", "call_id": "call_1", "name": "get_current_time", "arguments": {}})
                events.put(event("idle"))
                events.put(event("turn.completed", turn={"id": "sub_turn", "subagent_id": "sub_1"}))
                events.put(event("requires_action", event_id="event_action"))
                events.put(event("requires_action", event_id="event_action"))
            else:
                results.append(incoming)
                pending.clear()
                events.put(event("turn.output_text.delta", item_id="msg_1", content_index=0, delta="Hola"))
                events.put(event("turn.output_text.done", item_id="msg_1", content_index=0, text="Hola, soy Shoko."))
                events.put(event("turn.completed", turn={"id": "turn_1", "subagent_id": None}))
            handler.respond(200, {})
        else:
            handler.respond(200, {"id": "sess_returned", "status": "idle", "required_actions": list(pending)})

    with server_for(router) as (api, requests):
        state = client.State(tmp_path / "state.json")
        agent_id = client.ensure_agent(api, state, client.HERE / "agent.json")
        assert client.ensure_agent(api, state, client.HERE / "agent.json") == agent_id
        session = api.request("POST", "/agents/sessions", {"agent_id": agent_id, "environment": client.read_object(client.HERE / "environment.json")})
        chat = client.Chat(api, state, session["id"])
        chat.run_turn("Hola, Shoko")
    assert len(results) == 1
    assert results[0]["turn_id"] == "turn_1"
    assert results[0]["call_id"] == "call_1"
    assert results[0]["success"] is True
    assert json.loads(results[0]["output"])["utc"].endswith("+00:00")
    assert capsys.readouterr().out == "Hola, soy Shoko.\n"
    saved = client.read_object(state.path)
    assert saved["agent_id"] == "agent_returned"
    assert saved["last_turn_status"] == "completed"
    assert FAKE_KEY not in state.path.read_text()
    assert sum(path == "/v1/agents" for _, path, _, _ in requests) == 1
    for _, _, headers, _ in requests:
        assert headers["Authorization"] == "Bearer " + FAKE_KEY
        assert headers["OpenAI-Project"] == client.PROJECT
        assert headers["OpenAI-Beta"] == "agents=v1"


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_real_curl_http_errors_are_redacted_and_not_retried(status):
    def router(handler, body):
        handler.respond(status, {"error": {"message": "Invalid key " + FAKE_KEY}})

    with server_for(router) as (api, requests):
        with pytest.raises(client.ShokoError) as error:
            api.request("POST", "/agents", {"model": "gpt-5.6-terra"})
    assert f"HTTP {status}" in str(error.value)
    assert "req_test" in str(error.value)
    assert FAKE_KEY not in str(error.value)
    assert len(requests) == 1


def test_real_curl_eof_is_not_success(tmp_path):
    def router(handler, body):
        if handler.path.endswith("/events?stream=true"):
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        else:
            handler.respond(200, {"status": "idle"})

    with server_for(router) as (api, _):
        chat = client.Chat(api, client.State(tmp_path / "state.json"), "sess_1")
        with pytest.raises(client.ShokoError, match="before a root turn ended"):
            chat.run_turn("hello")


def test_real_curl_pagination():
    def router(handler, body):
        second = "after=item_1" in handler.path
        handler.respond(200, {"data": [{"id": "item_2" if second else "item_1"}], "has_more": not second, "last_id": "item_2" if second else "item_1"})

    with server_for(router) as (api, requests):
        assert list(api.list_all("/agents/sessions/sess_1/items")) == [{"id": "item_1"}, {"id": "item_2"}]
    assert len(requests) == 2


def test_sse_multiline_comments_crlf_and_done():
    stream = io.StringIO(': heartbeat\r\nevent: test\r\ndata: {"delta":\r\ndata: "ñ"}\r\n\r\ndata: [DONE]\r\n\r\n')
    assert list(client.parse_sse(stream)) == [{"type": "test", "delta": "ñ"}]


@pytest.mark.parametrize("value", ['data: {"type":"x"}', 'data: invalid\n\n', 'data: []\n\n'])
def test_malformed_sse_fails(value):
    with pytest.raises(client.ShokoError):
        list(client.parse_sse(io.StringIO(value)))


class FakeAPI:
    key = FAKE_KEY

    def __init__(self):
        self.requests = []

    def request(self, method, path, body=None):
        self.requests.append((method, path, body))
        return {}


@pytest.mark.parametrize("kind", ["turn.failed", "turn.cancelled", "environment.failed", "failed"])
def test_lifecycle_failures_return_errors(kind, tmp_path):
    chat = client.Chat(FakeAPI(), client.State(tmp_path / "state.json"), "sess_1")
    with pytest.raises(client.ShokoError):
        chat.handle(event(kind, turn={"id": "turn_1", "subagent_id": None}))


def test_subagent_completion_and_idle_do_not_finish_root(tmp_path):
    chat = client.Chat(FakeAPI(), client.State(tmp_path / "state.json"), "sess_1")
    assert chat.handle(event("idle")) is False
    assert chat.handle(event("turn.failed", turn={"subagent_id": "sub_1"})) is False
    assert chat.handle(event("turn.completed", turn={"subagent_id": "sub_1"})) is False


def test_done_without_deltas_and_recovery_deduplication(tmp_path, capsys):
    chat = client.Chat(FakeAPI(), client.State(tmp_path / "state.json"), "sess_1")
    done = event("turn.output_text.done", item_id="msg_1", text="Final answer")
    chat.handle(done)
    chat.handle(event("turn.output_text.delta", item_id="msg_1", delta="duplicate"))
    chat.handle(done)
    assert capsys.readouterr().out == "Final answer\n"


def test_tool_result_is_reused_after_restart_and_unknown_tools_fail(tmp_path):
    state = client.State(tmp_path / "state.json")
    api = FakeAPI()
    chat = client.Chat(api, state, "sess_1")
    action = {"type": "function_call", "name": "get_current_time", "arguments": {}, "turn_id": "turn_1", "call_id": "call_1"}
    chat.required_actions({"required_actions": [action, action]})
    first = api.requests[0][2]
    assert len(api.requests) == 1
    recovered = client.Chat(api, client.State(state.path), "sess_1")
    recovered.required_actions({"required_actions": [action]})
    assert api.requests[1][2] == first
    failed = client.function_result({**action, "name": "run_shell", "arguments": {"command": "anything"}})
    assert failed["success"] is False
    assert "Unsupported function" in failed["error"]
    malformed = client.function_result({**action, "arguments": "{"})
    assert malformed["success"] is False


def test_missing_key_fails_before_network_or_state_write(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    state = tmp_path / "state.json"
    assert client.main(["--once", "--state", str(state)]) == 1
    assert "OPENAI_API_KEY is missing" in capsys.readouterr().err
    assert not state.exists()


def test_credentials_never_appear_in_curl_argv(monkeypatch):
    processes = []
    real_popen = client.subprocess.Popen

    def capture(args, **kwargs):
        processes.append(args)
        return real_popen(args, **kwargs)

    monkeypatch.setattr(client.subprocess, "Popen", capture)
    with server_for(lambda handler, body: handler.respond(200, {})) as (api, _):
        api.request("GET", "/agents")
    assert processes
    assert FAKE_KEY not in json.dumps(processes)
    assert "--disable" in processes[0]


def test_config_change_requires_explicit_new_agent(tmp_path):
    state = client.State(tmp_path / "state.json")
    state.save(agent_id="agent_1", definition_sha256="different")
    with pytest.raises(client.ShokoError, match="--new-agent"):
        client.ensure_agent(FakeAPI(), state, client.HERE / "agent.json")


def test_state_rejects_wrong_project_and_path_like_id(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"project":"proj_other"}')
    with pytest.raises(client.ShokoError, match="another OpenAI project"):
        client.State(path)
    with pytest.raises(client.ShokoError, match="invalid resource ID"):
        client.resource_id("../sessions")


def test_watch_restores_history_before_buffered_events_without_resending(tmp_path, capsys):
    class RecoveryAPI(FakeAPI):
        @contextmanager
        def open(self, *args, **kwargs):
            self.requests.append(("STREAM", args[1], None))
            yield self

        def list_all(self, path):
            assert self.requests[0][0] == "STREAM"
            yield {"id": "msg_saved", "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "Saved answer"}]}

        def request(self, method, path, body=None):
            super().request(method, path, body)
            if "/turns?" in path:
                return {"data": [{"id": "turn_1", "status": "in_progress"}]}
            return {"status": "in_progress", "required_actions": []}

        def events(self):
            yield event("turn.output_text.delta", item_id="msg_saved", delta="duplicate")
            yield event("turn.output_text.done", item_id="msg_saved", text="Saved answer")
            yield event("turn.output_text.done", item_id="msg_new", text="Continued answer")
            yield event("turn.completed", turn={"id": "turn_1", "subagent_id": None})

    api = RecoveryAPI()
    chat = client.Chat(api, client.State(tmp_path / "state.json"), "sess_1")
    chat.run_turn()
    assert capsys.readouterr().out == "Saved answer\nContinued answer\n"
    assert all(method != "POST" for method, _, _ in api.requests)


def test_cli_initial_message_and_reuse_saved_session(tmp_path, monkeypatch):
    class AppAPI(FakeAPI):
        @contextmanager
        def open(self, *args, **kwargs):
            yield self

        def events(self):
            yield event("turn.completed", turn={"id": "turn_1", "subagent_id": None})

        def request(self, method, path, body=None):
            super().request(method, path, body)
            if path == "/agents":
                return {"id": "agent_created"}
            if path == "/agents/sessions":
                assert body["agent_id"] == "agent_created"
                return {"id": "sess_created"}
            return {"status": "idle"}

    api = AppAPI()
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    monkeypatch.setattr(client, "CurlAPI", lambda *a, **kw: api)
    path = tmp_path / "state.json"
    assert client.main(["run", "--once", "--state", str(path)]) == 0
    assert client.read_object(path)["session_id"] == "sess_created"
    messages = [body for method, endpoint, body in api.requests if method == "POST" and endpoint.endswith("/events")]
    assert messages[0]["events"][0]["input"][0]["content"][0]["text"] == client.INITIAL_MESSAGE
    assert client.main(["run", "--resume", "--message", "follow up", "--once", "--state", str(path)]) == 0
    assert sum(endpoint == "/agents/sessions" for _, endpoint, _ in api.requests) == 1
    assert api.requests[-1][2]["events"][0]["input"][0]["content"][0]["text"] == "follow up"
