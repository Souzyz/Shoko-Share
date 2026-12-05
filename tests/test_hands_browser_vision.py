"""Web pixels through the actual conversation, runner and local vision port."""
from dataclasses import replace
import asyncio
import io
import time

from PIL import Image
import pytest

from asuna.hands.intent import parse
from asuna.hands.models import Capture, Rect, TaskState
from test_hands_resource_context import ContextBrowser, do
from test_hands_conversation import compose, wait_done
from test_conversation import NOW, db, persona_dir  # noqa: F401


class VisualBrowser(ContextBrowser):
    def __init__(self):
        super().__init__()
        self.images = []
        self.capture_race = False

    async def screenshot(self, *, max_width=1400, tab_id=None):
        target = tab_id or self.page.tab_id
        output = io.BytesIO()
        Image.new('RGB', (160, 100), (20, 140, 210)).save(output, format='PNG')
        self.images.append((target, output.getvalue()))
        if self.capture_race:
            self.pages[target] = replace(self.pages[target], nav_id='different-document')
            self.page = self.pages[target]
        return Capture(capture_id=f'image-{len(self.images)}', hwnd=None,
                       rect=Rect(0, 0, 160, 100), png=output.getvalue(),
                       width=160, height=100, taken_monotonic=time.monotonic())


def setup(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    browser = VisualBrowser()
    service.ports.browser = browser
    service._settings = service.settings.model_copy(update={'browser_mode': 'personal'})
    descriptions = []

    async def describe(capture):
        descriptions.append(capture.png)
        assert Image.open(io.BytesIO(capture.png)).getpixel((80, 50)) == (20, 140, 210)
        return 'Una imagen azul ficticia; interpretación local.'

    service.ports.describe_vision = describe
    return conversation, provider, service, browser, descriptions


@pytest.mark.parametrize('text', [
    'Mira las imágenes de esta página', 'Describe las fotos de mi pestaña',
    'Mira mi pestaña conectada', 'Describe mi página',
    'Look at the images in my tab', 'Describe the pictures on this page',
])
def test_visual_request_is_a_visual_plan(text):
    request = parse(text)
    assert request and request.spec and request.spec.params[0].get('visual') is True


@pytest.mark.parametrize('text', ['No mires las imágenes de esta página',
    'Mira las imágenes de esta página mañana', 'Cómo puedo mirar las imágenes de mi página',
    'mi amigo dijo: mira las imágenes de esta página'])
def test_visual_request_does_not_claim_negated_quoted_or_future_goals(text):
    request = parse(text)
    assert request is None or request.spec is None


async def test_chat_sees_pixels_and_that_image_returns_to_same_tab(db, persona_dir):
    conversation, provider, service, browser, descriptions = setup(db, persona_dir)
    try:
        proposal = await conversation.handle('s1', 'Mira las imágenes de esta página', now=NOW)
        assert proposal.hands_task_id, proposal.text
        assert 'local' in proposal.text and not browser.images
        await conversation.handle('s1', 'sí', now=NOW)
        first = await wait_done(service, proposal.hands_task_id)
        assert first.state is TaskState.COMPLETED and 'imagen azul' in first.report
        assert 'puede equivocarse' in first.report
        browser.page = browser.pages['user-2']
        again = await do(conversation, service, 'Describe esa imagen')
        assert again.state is TaskState.COMPLETED, again.report
        assert [target for target, _ in browser.images] == ['user-1', 'user-1']
        assert len(descriptions) == 2 and not browser.reads and provider.call_count == 0
        assert ('switch', 'user-1') in browser.calls
    finally:
        await service.aclose()


@pytest.mark.parametrize('stage', ['before_followup', 'capture', 'inference', 'revoked'])
async def test_changed_page_never_becomes_a_current_visual_description(db, persona_dir, stage):
    conversation, provider, service, browser, descriptions = setup(db, persona_dir)
    try:
        if stage == 'before_followup':
            await do(conversation, service, 'Mira mi pestaña')
            browser.pages['user-1'] = replace(browser.page, nav_id='new')
            browser.page = browser.pages['user-1']
            goal = 'Describe esa imagen'
        else:
            goal = 'Mira mi pestaña'
            browser.capture_race = stage == 'capture'
            if stage in ('inference', 'revoked'):
                async def changed(capture):
                    descriptions.append(capture.png)
                    if stage == 'revoked':
                        browser.pages.clear()
                    else:
                        browser.pages['user-1'] = replace(browser.page, nav_id='new')
                    return 'OLD CONTENT MUST NOT REACH THE REPORT'
                service.ports.describe_vision = changed
        result = await do(conversation, service, goal)
        assert result.state is not TaskState.COMPLETED
        assert 'OLD CONTENT' not in result.report and 'imagen azul' not in result.report
        if stage == 'capture':
            assert descriptions == []
        if stage == 'before_followup':
            assert len(browser.images) == len(descriptions) == 1
    finally:
        await service.aclose()


@pytest.mark.parametrize('case', ['expired', 'session'])
async def test_web_image_reference_does_not_leak_across_time_or_chat(db, persona_dir, case):
    from datetime import timedelta
    conversation, provider, service, browser, descriptions = setup(db, persona_dir)
    try:
        await do(conversation, service, 'Mira mi pestaña')
        if case == 'expired':
            later = service.now() + timedelta(minutes=16)
            service._clock = lambda: later
        reply = await conversation.handle('s2' if case == 'session' else 's1', 'Describe esa imagen', now=NOW)
        assert not reply.hands_task_id and 'referencia reciente' in reply.text
        assert len(browser.images) == 1 and provider.call_count == 0
    finally:
        await service.aclose()


async def test_unavailable_vision_does_not_fall_back_to_remote_or_claim_seen_pixels(db, persona_dir):
    conversation, provider, service, browser, _ = setup(db, persona_dir)
    service.ports.describe_vision = None
    try:
        result = await do(conversation, service, 'Mira mi pestaña')
        assert result.state is TaskState.FAILED
        assert not browser.images and not browser.reads and provider.call_count == 0
    finally:
        await service.aclose()


async def test_stop_during_vision_cancels_inference_without_publishing_a_result(db, persona_dir):
    conversation, provider, service, browser, _ = setup(db, persona_dir)
    started, cancelled = asyncio.Event(), asyncio.Event()
    async def wait(capture):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    service.ports.describe_vision = wait
    try:
        proposal = await conversation.handle('s1', 'Mira mi pestaña', now=NOW)
        assert proposal.hands_task_id
        await conversation.handle('s1', 'sí', now=NOW)
        await asyncio.wait_for(started.wait(), 3)
        await conversation.handle('s1', 'detente', now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        assert result.state is TaskState.STOPPED and cancelled.is_set()
        assert provider.call_count == 0
    finally:
        await service.aclose()


@pytest.mark.parametrize('navigated', [False, True])
async def test_cdp_screenshot_pins_the_requested_tab_and_discards_navigation(tmp_path, monkeypatch, navigated):
    import base64
    from asuna.hands.cdp.browser import ShokoBrowser
    from asuna.hands.models import HandsError
    from test_hands_cdp import _FakeConn
    browser = ShokoBrowser(profile_dir=str(tmp_path / 'browser'))
    data = io.BytesIO()
    Image.new('RGB', (160, 100), (20, 140, 210)).save(data, format='PNG')
    def respond(method, params, session_id):
        assert session_id == 'session-shared'
        if method == 'Page.getLayoutMetrics':
            return {'cssVisualViewport': {'clientWidth': 160, 'clientHeight': 100}}
        if method == 'Page.captureScreenshot':
            return {'data': base64.b64encode(data.getvalue()).decode()}
    conn = _FakeConn(respond=respond)
    browser._conn = conn
    selected, navigations = [], []
    async def page(tab_id):
        selected.append(tab_id)
        return 'tab-shared', 'session-shared'
    async def frame(session_id):
        navigations.append(session_id)
        return 'frame', 'changed' if navigated and len(navigations) > 1 else 'initial', 'https://fixture.test/'
    async def world(*args):
        return 1
    async def evaluate(*args):
        return {'value': 1}
    monkeypatch.setattr(browser, '_page', page)
    monkeypatch.setattr(browser, '_main_frame', frame)
    monkeypatch.setattr(browser, '_world', world)
    monkeypatch.setattr(browser, '_eval', evaluate)
    if navigated:
        with pytest.raises(HandsError) as failure:
            await browser.screenshot(tab_id='tab-shared')
        assert failure.value.code == 'navigation_changed' and not failure.value.attempted
    else:
        result = await browser.screenshot(tab_id='tab-shared')
        assert result.png == data.getvalue() and result.hwnd is None
    assert selected == ['tab-shared'] and len(navigations) == 2
