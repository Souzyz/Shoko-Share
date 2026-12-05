"""Chat real y adaptador Spotify con UIA ficticia y estado independiente."""
from __future__ import annotations

from dataclasses import replace
from urllib.parse import quote

import pytest

from asuna.hands import intent
from asuna.hands.models import ActionRequest, HandsError, Rect, StepStatus, TaskScope, TaskState, UiElement, UiSnapshot
from asuna.hands.policy import HandsPolicy, PolicyContext
from asuna.hands.spotify import SpotifyController, playback, tracks_in
from asuna.hands.tools import validate
from hands_fakes import FakeDesktop
from test_hands_conversation import compose, wait_done
from test_conversation import NOW, db, persona_dir  # noqa: F401


class SpotifyDesktop(FakeDesktop):
    def __init__(self):
        super().__init__()
        self.window = self.add_foreign("spotify.exe", "Spotify ficticio")
        self.query = ""
        self.navigation = ""
        self.dropdown = False
        self.playing = False
        self.title = "Canción anterior"
        self.artist = "Artista anterior"
        self.position = 10
        self.advance = True
        self.ignore_pause = False
        self.stale_search = False
        self.replace_control = False
        self.ignore_play = False
        self.lose_after_play = False
        self.replace_query = False
        self.nodes = {}
        self.results = [("Luz de prueba", "Artista ficticio", "1" * 22),
                        ("Otra canción", "Otro artista", "2" * 22)]

    async def snapshot(self, hwnd, expect_pid, *, max_nodes=400, max_depth=14):
        self._check(hwnd, expect_pid)
        if self.lose_after_play and self.playing:
            raise HandsError("target_gone", "La ventana desapareció.")
        self.epoch += 1
        nodes = []
        def add(role, name="", *, parent=None, aid="", value=None, patterns=()):
            ref = f"e{self.epoch}.{len(nodes) + 1}"
            element = UiElement(ref, hwnd, role, name, aid, "", Rect(0, 0, 100, 30), True,
                                True, False, False, patterns, value=value, parent=parent)
            nodes.append(element)
            self.nodes[ref] = element
            return ref
        root = add("window", "Spotify ficticio")
        add("combobox", "What do you want to play?", parent=root, value=self.query, patterns=("value",))
        bar = add("group", "Now playing bar", parent=root)
        add("hyperlink", self.title, parent=bar)
        add("hyperlink", self.artist, parent=bar)
        controls = add("group", "Player controls", parent=bar)
        add("button", "Pause" if self.playing else "Play", parent=controls, aid="player", patterns=("invoke",))
        if self.playing and self.advance:
            self.position += 1
        add("text", f"{self.position // 60}:{self.position % 60:02}", parent=bar)
        add("text", "4:00", parent=bar)
        if self.dropdown:
            dropdown = add("list", parent=root, aid="search-dropdown")
            suggestion = add("dataitem", self.query.lower(), parent=dropdown, aid="query")
            cell = add("dataitem", self.query.lower(), parent=suggestion, aid="query-cell")
            add("hyperlink", self.query.lower(), parent=cell, aid="query-link", patterns=("invoke",),
                value="https://xpui.app.spotify.com/search/" + quote(self.query.lower(), safe=""))
        if self.navigation:
            add("hyperlink", "Songs", parent=root,
                value="https://xpui.app.spotify.com/search/" + quote(self.navigation, safe="") + "/tracks")
            results = add("datagrid", "Search results", parent=root)
            for number, (title, artist, track_id) in enumerate(self.results):
                row = add("dataitem", title, parent=results)
                add("hyperlink", title, parent=row, value="https://xpui.app.spotify.com/track/" + track_id)
                add("dataitem", "Song • " + artist, parent=row)
                add("button", "Play " + title, parent=row, aid=f"track-{number}", patterns=("invoke",))
            add("text", "Search results", parent=root)
            if not self.results:
                add("text", "No results found", parent=root)
        return UiSnapshot(hwnd, self.epoch, tuple(nodes))

    async def element(self, ref, *, hwnd=None, expect_pid=None):
        self._check(hwnd, expect_pid)
        node = self.nodes[ref]
        if self.replace_control and node.role == "button":
            return replace(node, name="Add to Liked Songs")
        if self.replace_query and node.automation_id == "query-link":
            return replace(node, value="https://xpui.app.spotify.com/search/another-query")
        return node

    async def set_value(self, ref, text, *, hwnd=None, expect_pid=None):
        node = await self.element(ref, hwnd=hwnd, expect_pid=expect_pid)
        assert node.role == "combobox"
        self.calls.append("spotify_query")
        self.query = text
        self.dropdown = True
        return text

    async def click(self, hwnd, expect_pid, *, ref=None, **kwargs):
        raise HandsError("target_changed", "otro elemento cubre el objetivo")

    async def invoke(self, ref, *, hwnd=None, expect_pid=None):
        node = await self.element(ref, hwnd=hwnd, expect_pid=expect_pid)
        if node.automation_id == "query-link":
            self.calls.append("spotify_search")
            self.dropdown = False
            self.query = self.query.lower()
            if not self.stale_search:
                self.navigation = self.query
        elif node.automation_id == "player":
            if self.playing:
                self.calls.append("spotify_pause")
                if not self.ignore_pause:
                    self.playing = False
            else:
                self.calls.append("spotify_play")
                if not self.ignore_play:
                    self.playing = True
        else:
            assert node.automation_id.startswith("track-") and node.name.startswith("Play ")
            self.calls.append("spotify_play_result")
            if not self.ignore_play:
                self.title, self.artist, _ = self.results[int(node.automation_id.split("-")[1])]
                self.playing = True
                self.position = 0


@pytest.fixture(autouse=True)
def fast_spotify(monkeypatch):
    monkeypatch.setattr("asuna.hands.runner.GUARD_GRACE_S", 0)
    monkeypatch.setattr("asuna.hands.executor.Executor._spotify_controller",
                        lambda self: SpotifyController(self.desktop, settle_s=.01, poll_s=.001))


def compose_spotify(db, persona_dir):
    conversation, provider, service, _ = compose(db, persona_dir)
    desktop = SpotifyDesktop()
    service.ports.desktop = desktop
    return conversation, provider, service, desktop


@pytest.mark.parametrize('mode', ['loading', 'truncated'])
async def test_player_status_recovers_from_incomplete_controls_before_acting(db, persona_dir, monkeypatch, mode):
    conversation, provider, service, desktop = compose_spotify(db, persona_dir)
    original = desktop.snapshot
    probes = []
    async def loading(*args, **kwargs):
        snapshot = await original(*args, **kwargs)
        probes.append(kwargs.get('max_nodes'))
        if (mode == 'loading' and len(probes) == 1) or (mode == 'truncated' and kwargs.get('max_nodes') == 500):
            return replace(snapshot, elements=(), truncated=mode == 'truncated')
        return snapshot
    monkeypatch.setattr(desktop, 'snapshot', loading)
    try:
        reply = await conversation.handle('s1', 'Qué suena en Spotify', now=NOW)
        await conversation.handle('s1', 'sí', now=NOW)
        result = await wait_done(service, reply.hands_task_id)
        assert result.state is TaskState.COMPLETED, result.report
        assert len(probes) >= 2
        if mode == 'truncated':
            assert 5000 in probes
        assert not any(name.startswith('spotify_') for name in desktop.calls)
        assert provider.call_count == 0
    finally:
        await service.aclose()


@pytest.mark.parametrize('mode', ['casefold', 'delayed'])
async def test_search_waits_for_its_value_without_typing_it_twice(db, persona_dir, monkeypatch, mode):
    conversation, provider, service, desktop = compose_spotify(db, persona_dir)
    original = desktop.snapshot
    hidden = False
    async def rendered(*args, **kwargs):
        nonlocal hidden
        snapshot = await original(*args, **kwargs)
        if desktop.query and (mode == 'casefold' or not hidden):
            hidden = True
            value = desktop.query.casefold() if mode == 'casefold' else ''
            snapshot = replace(snapshot, elements=tuple(replace(e, value=value) if e.role == 'combobox' else e for e in snapshot.elements))
        return snapshot
    monkeypatch.setattr(desktop, 'snapshot', rendered)
    try:
        reply = await conversation.handle('s1', 'Busca Luz de prueba en Spotify', now=NOW)
        await conversation.handle('s1', 'sí', now=NOW)
        result = await wait_done(service, reply.hands_task_id)
        assert result.state is TaskState.COMPLETED, result.report
        assert hidden
        assert desktop.calls.count('spotify_query') == 1 and desktop.calls.count('spotify_search') == 1
        assert provider.call_count == 0
    finally:
        await service.aclose()


@pytest.mark.parametrize("text,operation", [
    ("Busca Luz de prueba en Spotify", "search"), ("Search for Test Song on Spotify", "search"),
    ("Reproduce Luz de prueba en Spotify", "search_play"), ("play Test Song on Spotify", "search_play"),
    ("Pausa Spotify", "pause"), ("pause Spotify", "pause"), ("reanuda Spotify", "play"),
    ("play Spotify", "play"), ("¿Qué suena en Spotify?", "status"), ("what's playing on Spotify?", "status"),
    ("Can you pause Spotify for me?", "pause"), ("Pausa Spotify, por favor", "pause"),
])
def test_spotify_chat_grammar(text, operation):
    request = intent.parse(text)
    assert request.spec.params[0]["operation"] == operation
    assert intent.routes_for(request.spec) == ("desktop",)


@pytest.mark.parametrize("text", ["no reproduzcas Luz en Spotify", "recuérdame pausar Spotify",
                                  "pausa Spotify mañana", "mi amigo dijo: pausa Spotify",
                                  "busca cosas en Spotify ```code```", "cómo se pausa Spotify"])
def test_spotify_does_not_intercept_quotes_negations_or_later(text):
    assert intent.parse(text) is None


async def test_search_play_pause_and_readback_through_chat(db, persona_dir):
    conversation, provider, service, desktop = compose_spotify(db, persona_dir)
    async def do(text):
        before = list(desktop.calls)
        proposal = await conversation.handle("s1", text, now=NOW)
        assert proposal.hands_task_id
        assert desktop.calls == before
        await conversation.handle("s1", "sí", now=NOW)
        final = await wait_done(service, proposal.hands_task_id)
        assert final.state is TaskState.COMPLETED, final.report
        return final
    found = await do("Busca Luz de prueba en Spotify")
    assert "Luz de prueba — Artista ficticio" in found.report and not desktop.playing
    played = await do("Reproduce Luz de prueba en Spotify")
    assert "comprobé que avanza" in played.report and desktop.playing and desktop.position > 0
    assert desktop.title == "Luz de prueba" and desktop.calls.count("spotify_play_result") == 1
    paused = await do("Pausa Spotify")
    assert not desktop.playing and "en pausa" in paused.report
    status = await do("Qué suena en Spotify")
    assert "en pausa" in status.report and "Luz de prueba" in status.report and provider.call_count == 0


@pytest.mark.parametrize("failure", ["frozen", "ignored", "replacement", "stale_search"])
async def test_chat_never_claims_playback_without_effect_evidence(db, persona_dir, failure):
    conversation, provider, service, desktop = compose_spotify(db, persona_dir)
    if failure == "frozen":
        desktop.advance = False
    elif failure == "ignored":
        desktop.ignore_play = True
    elif failure == "replacement":
        desktop.replace_control = True
    else:
        desktop.navigation = "old query"
        desktop.stale_search = True
    proposal = await conversation.handle("s1", "Reproduce Luz de prueba en Spotify", now=NOW)
    assert proposal.hands_task_id and not desktop.calls
    await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, proposal.hands_task_id)
    assert final.state is not TaskState.COMPLETED and "Sin comprobar" in final.report
    if failure in ("replacement", "stale_search"):
        assert not desktop.playing and "spotify_play_result" not in desktop.calls
    assert provider.call_count == 0


@pytest.mark.parametrize("process,apps", [("notepad.exe", ("spotify",)), ("spotify.exe", ()),
                                         ("opera.exe", ("spotify",))])
def test_spotify_tools_do_not_grant_control_to_other_apps(process, apps):
    desktop = SpotifyDesktop()
    window = replace(desktop.window, process=process)
    action = ActionRequest(tool="spotify.play", params={"window": "v1"})
    spec, params = validate(action)
    result = HandsPolicy().check(action, spec, params, PolicyContext(scope=TaskScope(routes=("desktop",), apps=apps), window=window))
    assert result.verdict == "deny"


async def test_search_result_changed_before_play_is_not_replaced_by_rank():
    desktop = SpotifyDesktop()
    controller = SpotifyController(desktop, settle_s=.01, poll_s=.001)
    result = await controller.search(desktop.window, "Luz")
    desktop.results[0] = ("Otra cosa", "Artista ajeno", "3" * 22)
    from asuna.hands.models import HandsError
    with pytest.raises(HandsError):
        await controller.set_playback(desktop.window, playing=True, search=result, index=1)
    assert not desktop.playing


async def test_pause_already_paused_is_idempotent():
    desktop = SpotifyDesktop()
    status = await SpotifyController(desktop).set_playback(desktop.window, playing=False)
    assert status["state"] == "paused" and not desktop.calls


@pytest.mark.parametrize("stale", [False, True])
async def test_empty_results_require_the_current_query(stale):
    desktop = SpotifyDesktop()
    desktop.results = []
    desktop.navigation = "old query"
    desktop.stale_search = stale
    controller = SpotifyController(desktop, settle_s=.01, poll_s=.001)
    if stale:
        with pytest.raises(HandsError) as error:
            await controller.search(desktop.window, "No matching music")
        assert error.value.attempted
    else:
        result = await controller.search(desktop.window, "No matching music")
        assert not result.tracks
    assert desktop.calls == ["spotify_query", "spotify_search"]


async def test_changed_suggestion_url_never_invoked():
    desktop = SpotifyDesktop()
    desktop.replace_query = True
    with pytest.raises(HandsError) as error:
        await SpotifyController(desktop).search(desktop.window, "Luz")
    assert error.value.attempted and desktop.calls == ["spotify_query"]


async def test_lost_observation_after_play_remains_uncertain_through_chat(db, persona_dir):
    conversation, _, service, desktop = compose_spotify(db, persona_dir)
    desktop.lose_after_play = True
    proposal = await conversation.handle("s1", "Reproduce Luz de prueba en Spotify", now=NOW)
    await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, proposal.hands_task_id)
    assert desktop.playing and desktop.calls.count("spotify_play_result") == 1
    assert final.state is not TaskState.COMPLETED
    step = next(s for s in final.steps if s.tool == "spotify.play")
    assert step.status is StepStatus.UNCERTAIN and "Sin comprobar" in final.report
