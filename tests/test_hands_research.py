"""Chat -> production planner -> source validation -> real filesystem -> independent read."""
import copy
import asyncio
from dataclasses import replace
import json

import pytest

from asuna.hands.files import WorkspaceFiles
from asuna.hands.intent import parse, routes_for
from asuna.hands.models import TaskIntent, TaskState
from asuna.hands.ports import PageInfo, WebElement, WebSnapshot
from asuna.hands.research import Source, search_links, validate_evidence
from asuna.llm.providers.fake import FakeProvider
from test_hands_browser_chat import ConnectedTabs
from test_hands_conversation import compose, wait_done, NOW, db, persona_dir  # noqa: F401

QUOTES = ["Precio del modelo Alpha: 125 EUR", "Precio del modelo Beta: 140 EUR"]
DATA = {"rows": [{"label": "precio", "evidence": [{"source": n + 1, "quote": q} for n, q in enumerate(QUOTES)]}]}


class ResearchBrowser(ConnectedTabs):
    def __init__(self):
        super().__init__()
        self.texts = {"https://one.test/": QUOTES[0], "https://two.test/": QUOTES[1]}
        self.reads = []
        self.truncated = False

    async def new_tab(self, url="about:blank"):
        number = len(self.pages) + 1
        self.page = PageInfo(f"new-{number}", url, f"Fuente {number}", f"nav-{number}")
        self.pages[self.page.tab_id] = self.page
        self.calls.append(("new", url))
        return self.page

    async def navigate(self, url):
        self.page = replace(self.page, url=url, nav_id=self.page.nav_id + "next")
        self.pages[self.page.tab_id] = self.page
        self.calls.append(("navigate", url))
        return self.page

    async def read_text(self, **kwargs):
        self.reads.append(self.page.tab_id)
        return self.texts[self.page.url], self.truncated

    async def snapshot(self, **kwargs):
        return WebSnapshot(self.page, tuple(WebElement(f"w1.{n}", "link", "Monitores precio", href=url)
            for n, url in enumerate(self.texts, 1)))


def setup(db, persona_dir, data=DATA):
    provider = FakeProvider(script=[json.dumps(data, ensure_ascii=False)], capture_requests=True)
    conversation, _, service, _ = compose(db, persona_dir, with_planner=True, provider=provider)
    browser = ResearchBrowser()
    service.ports.browser = browser
    service.ports.files = WorkspaceFiles()
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    return conversation, provider, service, browser


@pytest.mark.parametrize("text,mode", [
    ('Compara mis pestañas por precio y guarda el informe en «C:\\Datos\\Comparación.md»', "tabs"),
    ('Compara https://one.test/ y https://two.test/ por precio y guarda el informe en «C:\\Datos\\Comparación.md»', "urls"),
    ('Investiga y compara monitores por precio y guarda el informe en «C:\\Datos\\Comparación.md»', "search"),
    ('Compare my tabs by precio and save the report to "C:\\Datos\\Comparación.md"', "tabs"),
])
def test_compound_request_keeps_sources_criteria_case_and_narrow_scope(text, mode):
    request = parse(text)
    assert request.spec.intents == (TaskIntent.RESEARCH_WEB,)
    p = request.spec.params[0]
    assert p["mode"] == mode and p["folder"] == "C:\\Datos" and p["path"] == "Comparación.md"
    assert p["criteria"] == ["precio"] and p["compare"]
    assert routes_for(request.spec) == ("browser", "files")


@pytest.mark.parametrize("text", [
    '¿Cómo podría comparar mis pestañas y guardar un informe?',
    'No compara mis pestañas por precio y guarda en "C:\\Datos"',
    'Compara mis pestañas mañana y guarda en "C:\\Datos"',
    '```Compara mis pestañas y guarda en "C:\\Datos"```',
    'Investiga monitores para mí',
])
def test_no_action_for_advice_negation_future_or_conversation(text):
    result = parse(text)
    assert result is None or result.spec is None or TaskIntent.RESEARCH_WEB not in result.spec.intents


@pytest.mark.parametrize("mode", ["tabs", "urls", "search"])
async def test_comparison_from_chat_preserves_user_pages_and_checks_actual_file(db, persona_dir, tmp_path, mode):
    conversation, provider, service, browser = setup(db, persona_dir)
    path = tmp_path / "Comparación.md"
    subject = {"tabs": "mis pestañas", "urls": "https://one.test/ y https://two.test/", "search": "monitores"}[mode]
    original = dict(browser.pages)
    try:
        proposal = await conversation.handle("s1", f'Compara {subject} por precio y guarda el informe en «{path}»', now=NOW)
        assert proposal.hands_task_id, proposal.text
        assert not path.exists() and not browser.calls and provider.call_count == 0
        await conversation.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        assert result.state is TaskState.COMPLETED, result.report
        report = path.read_text(encoding="utf-8")
        assert all(q in report for q in QUOTES)
        assert "https://one.test/" in report and "https://two.test/" in report
        assert "no se verificó su veracidad" in report
        assert provider.call_count == 1 and len(browser.reads) == 4
        assert all(browser.pages[k] == v for k, v in original.items())
        assert [s.tool for s in result.steps][-2:] == ["files.write", "files.inspect"]
        record = await service._journal.get(result.task_id)
        assert record.data["scope"]["routes"] == ["browser", "files"]
    finally:
        await service.aclose()


@pytest.mark.parametrize("failure", ["fabrication", "other_source", "source_missing", "changed_quote", "changed_nav", "collision", "tamper", "partial"])
async def test_incomplete_or_changed_evidence_never_claims_complete(db, persona_dir, tmp_path, failure):
    data = copy.deepcopy(DATA)
    if failure == "fabrication":
        data["rows"][0]["evidence"][0]["quote"] = "Precio inventado: 15 EUR"
    elif failure == "other_source":
        data["rows"][0]["evidence"][0]["source"] = 2
    elif failure == "source_missing":
        data["rows"][0]["evidence"].pop()
    conversation, provider, service, browser = setup(db, persona_dir, data)
    path = tmp_path / "Informe.md"
    if failure == "collision":
        path.write_bytes(b"previous content")
    if failure == "partial":
        browser.truncated = True
    if failure in ("changed_quote", "changed_nav"):
        original = service.planner.research_compare
        async def changed(**kwargs):
            result = await original(**kwargs)
            if failure == "changed_quote":
                browser.texts["https://one.test/"] = "Precio del modelo Alpha: 999 EUR"
            else:
                browser.pages["user-1"] = replace(browser.pages["user-1"], nav_id="new-navigation")
            return result
        service.planner.research_compare = changed
    if failure == "tamper":
        class TamperedFiles(WorkspaceFiles):
            async def write_text(self, root, rel, text, **kwargs):
                result = await super().write_text(root, rel, text, **kwargs)
                path.write_bytes(b"changed after write")
                return result
        service.ports.files = TamperedFiles()
    try:
        proposal = await conversation.handle("s1", f'Compara mis pestañas por precio y guarda el informe en «{path}»', now=NOW)
        assert proposal.hands_task_id, proposal.text
        await conversation.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        if failure == "partial":
            assert result.state is TaskState.COMPLETED and "parcialmente" in result.report
            assert "Lectura: parcial" in path.read_text(encoding="utf-8")
        else:
            assert result.state is not TaskState.COMPLETED, result.report
            if failure == "collision":
                assert path.read_bytes() == b"previous content"
            elif failure == "tamper":
                assert path.read_bytes() == b"changed after write" and "no coincidió" in result.report
            elif failure == "source_missing":
                assert "No encontrado" in path.read_text(encoding="utf-8") and "1 dato" in result.report
            else:
                assert not path.exists()
    finally:
        await service.aclose()


@pytest.mark.parametrize("problem", ["too_many", "wrong_format", "one_url", "credentials"])
async def test_invalid_request_has_no_proposal_effects_or_model_call(db, persona_dir, tmp_path, problem):
    conversation, provider, service, browser = setup(db, persona_dir)
    subject = {"too_many": " y ".join(f"https://source{i}.test/" for i in range(7)),
               "wrong_format": "mis pestañas", "one_url": "https://one.test/",
               "credentials": "https://name:password@one.test/ y https://two.test/"}[problem]
    path = tmp_path / ("Informe.pdf" if problem == "wrong_format" else "Informe.md")
    try:
        result = await conversation.handle("s1", f'Compara {subject} por precio y guarda en «{path}»', now=NOW)
        assert not result.hands_task_id and not browser.calls and provider.call_count == 0
        assert not path.exists()
    finally:
        await service.aclose()


def test_search_links_are_observed_and_supported_redirects_are_unwrapped():
    elements = [WebElement("w1.1", "link", "Settings", href="https://duckduckgo.com/settings"),
                WebElement("w1.2", "link", "Monitor", href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fmaker.test%2FMonitor"),
                WebElement("w1.3", "link", "Monitor", href="javascript:alert(1)"),
                WebElement("w1.4", "link", "Help", href="https://help.test/"),
                WebElement("w1.5", "button", "Monitor", href="https://button.test/")]
    assert search_links(elements, "Monitor") == ["https://maker.test/Monitor", "https://help.test/"]


def test_model_cannot_add_actions_labels_or_unobserved_evidence():
    sources = [Source(n + 1, f"t{n}", None, q, False, "now") for n, q in enumerate(QUOTES)]
    assert validate_evidence(DATA, sources, ["precio"])
    assert validate_evidence({**DATA, "command": "run this"}, sources, ["precio"]) is None
    assert validate_evidence(DATA, sources, ["peso"]) is None
    bad = copy.deepcopy(DATA)
    bad["rows"][0]["evidence"][0]["source"] = True
    assert validate_evidence(bad, sources, ["precio"]) is None


@pytest.mark.parametrize("event", ["stop", "timeout", "provider_error"])
async def test_model_wait_can_be_stopped_or_fail_without_writing(db, persona_dir, tmp_path, event):
    from asuna.llm.providers.base import LLMConnectionError
    conversation, provider, service, browser = setup(db, persona_dir)
    entered, finish = asyncio.Event(), asyncio.Event()
    async def comparison(**kwargs):
        entered.set()
        if event == "timeout":
            raise TimeoutError()
        if event == "provider_error":
            raise LLMConnectionError("fixture")
        await finish.wait()
        return DATA
    service.planner.research_compare = comparison
    path = tmp_path / "Informe.md"
    try:
        proposal = await conversation.handle("s1", f'Compara mis pestañas por precio y guarda en «{path}»', now=NOW)
        await conversation.handle("s1", "sí", now=NOW)
        await asyncio.wait_for(entered.wait(), 5)
        if event == "stop":
            await conversation.handle("s1", "para", now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        assert result.state is not TaskState.COMPLETED and not path.exists()
        if event == "stop":
            assert result.state is TaskState.STOPPED
        else:
            assert "El modelo no pudo terminar" in result.report and "Fallo interno" not in result.report
    finally:
        finish.set()
        await service.aclose()


async def test_source_read_does_not_silently_drop_first_two_thousand_characters(db, persona_dir, tmp_path):
    conversation, provider, service, browser = setup(db, persona_dir)
    browser.texts["https://one.test/"] = QUOTES[0] + "\n" + "Información adicional. " * 170
    path = tmp_path / "Informe.md"
    try:
        proposal = await conversation.handle("s1", f'Compara mis pestañas por precio y guarda en «{path}»', now=NOW)
        await conversation.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        assert result.state is TaskState.COMPLETED, result.report
        assert QUOTES[0] in path.read_text(encoding="utf-8")
        assert QUOTES[0] in provider.captured_requests[0].messages[0].content
    finally:
        await service.aclose()
