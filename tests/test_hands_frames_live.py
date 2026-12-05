"""Real browser iframe regressions. Only owned profiles and synthetic pages."""
import hashlib
import os

import pytest

from asuna.hands.models import HandsError
from test_hands_cdp_live import servidor, propios, _navegador_silencioso, _by_name

pytestmark = [pytest.mark.hands_live, pytest.mark.skipif(
    os.name != "nt" or os.environ.get("SHOKO_HANDS_LIVE") != "1", reason="owned Windows browser opt-in")]


def pages(server):
    cross = server.base.replace("127.0.0.1", "localhost")
    server.page("/frames", f'''<title>Frame fixture</title><h1>Root marker</h1>
        <script>window.events=[];addEventListener('message',e=>events.push(e.data))</script>
        <input id="outside" aria-label="Outside field" type="password">
        <iframe id="same" src="/same" style="border:7px solid;width:500px;height:200px"></iframe>
        <iframe id="cross" src="{cross}/cross" style="margin:23px;border:7px solid;width:500px;height:230px"></iframe>
        <iframe id="hidden" src="/hidden" style="display:none"></iframe>''')
    for name in ("same", "cross", "nested", "hidden"):
        nested = f'<iframe src="{server.base}/nested" style="width:410px;height:170px"></iframe>' if name == "cross" else ""
        server.page("/"+name, f'''<h2>{name} marker</h2>
          <label>{name} field<input id="field" oninput="top.postMessage(['{name}','value',this.value],'*')"></label>
          <button id="button" onclick="top.postMessage(['{name}','clicked'],'*')">{name} button</button>
          <label>{name} choice<select onchange="top.postMessage(['{name}','choice',this.value],'*')">
            <option value="r">Red</option><option value="b">Blue</option></select></label>
          <input aria-label="{name} file" type="file" onchange="top.postMessage(['{name}','file',this.files[0].size],'*')">
          <input aria-label="{name} password" type="password" value="DO-NOT-READ">
          {nested}''')


async def evaluate(browser, expression):
    response = await browser._conn.call("Runtime.evaluate", {"expression":expression, "returnByValue":True},
                                        session_id=browser._pages[browser._current])
    assert not response.get("exceptionDetails"), response
    return response["result"].get("value")


@pytest.mark.parametrize("name", ["same", "cross", "nested"])
async def test_read_fill_click_select_and_upload_nested_document(tmp_path, servidor, propios, name):
    pages(servidor)
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base+"/frames")
    snapshot = await browser.snapshot()
    names = [e.name for e in snapshot.elements]
    for expected in ("same field", "cross field", "nested field"):
        assert names.count(expected) == 1, names
    assert "hidden field" not in names
    text, _ = await browser.read_text()
    assert all(x in text for x in ("same marker", "cross marker", "nested marker"))
    assert "hidden marker" not in text and "DO-NOT-READ" not in text
    field = _by_name(snapshot, name+" field")
    assert field.frame_id and field.frame_origin == (servidor.base.replace("127.0.0.1", "localhost") if name == "cross" else servidor.base)
    result = await browser.fill(field.ref, "Orion 849")
    assert not result.navigated
    assert [name,"value","Orion 849"] in await evaluate(browser, "events")
    await browser.press("Backspace", ref=field.ref)
    assert [name,"value","Orion 84"] in await evaluate(browser, "events")
    await browser.click(_by_name(snapshot, name+" button").ref)
    assert [name,"clicked"] in await evaluate(browser, "events")
    await browser.select_option(_by_name(snapshot, name+" choice").ref, "Blue")
    assert [name,"choice","b"] in await evaluate(browser, "events")
    payload = tmp_path/"payload.txt"; payload.write_bytes(b"frame fixture\n")
    await browser.upload(_by_name(snapshot, name+" file").ref, str(payload), expected_sha256=hashlib.sha256(payload.read_bytes()).hexdigest())
    assert [name,"file",payload.stat().st_size] in await evaluate(browser, "events")
    with pytest.raises(HandsError) as error:
        await browser.fill(_by_name(snapshot, name+" password").ref, "nope")
    assert error.value.code == "policy_denied" and not error.value.attempted


@pytest.mark.parametrize("name", ["same", "cross"])
async def test_frame_navigation_and_removal_invalidate_old_refs(tmp_path, servidor, propios, name):
    pages(servidor)
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base+"/frames")
    snapshot = await browser.snapshot()
    field = _by_name(snapshot, name+" field")
    await evaluate(browser, f"document.getElementById('{name}').src='/same?changed'")
    # Wait for a concrete replacement document, not an arbitrary delay.
    import asyncio
    async with asyncio.timeout(15):
        while not await evaluate(browser, f"(()=>{{const d=document.getElementById('{name}').contentDocument;return d&&d.URL.endsWith('?changed')&&d.readyState==='complete'}})()"):
            await asyncio.sleep(.05)
    new = await browser.snapshot()
    assert field.ref in browser._refs  # no epoch expiry can hide a missing navigation check
    with pytest.raises(HandsError) as error:
        await browser.fill(field.ref, "stale")
    assert error.value.code == "navigation_changed" and not error.value.attempted
    assert not any(e[-1] == "stale" for e in await evaluate(browser, "events"))
    current = next(e for e in new.elements if e.frame_id == field.frame_id and e.name == "same field")
    await browser.fill(current.ref, "fresh")
    assert ["same","value","fresh"] in await evaluate(browser, "events")
    await evaluate(browser, f"document.getElementById('{name}').remove()")
    with pytest.raises(HandsError) as error:
        await browser.click(current.ref)
    assert not error.value.attempted


@pytest.mark.parametrize("name", ["same", "cross"])
async def test_child_navigation_is_reported_without_changing_root_page(tmp_path, servidor, propios, name):
    pages(servidor)
    servidor.page("/"+name, '<a href="/nested?after">Navigate frame</a>')
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)
    root = await browser.navigate(servidor.base+"/frames")
    snapshot = await browser.snapshot()
    result = await browser.click(_by_name(snapshot,"Navigate frame").ref)
    assert result.navigated and result.page.nav_id == root.nav_id and result.page.url == root.url
    # The outcome was caused by the requested embedded navigation.
    from asuna.hands.cdp.frames import inventory
    frames = await inventory(browser,browser._pages[browser._current])
    assert any(f.url.endswith('/nested?after') for f in frames.items)


async def test_cross_frame_overlay_hidden_and_focus_theft(tmp_path, servidor, propios):
    pages(servidor)
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base+"/frames")
    snapshot = await browser.snapshot()
    button = _by_name(snapshot,"cross button")
    await evaluate(browser, "const o=document.createElement('div');o.id='cover';o.style='position:fixed;inset:0;z-index:999;background:white';document.body.append(o)")
    with pytest.raises(HandsError) as error:
        await browser.click(button.ref)
    assert not error.value.attempted and error.value.detail.get("reason") == "obscured"
    assert ["cross","clicked"] not in await evaluate(browser,"events")
    await evaluate(browser,"document.getElementById('cover').remove()")
    await browser.click(button.ref)
    assert ["cross","clicked"] in await evaluate(browser,"events")
    field = _by_name(snapshot,"same field")
    # An input listener redirects focus into the parent's password field.
    await evaluate(browser,"document.querySelector('#same').contentDocument.getElementById('field').oninput=()=>document.getElementById('outside').focus()")
    with pytest.raises(HandsError):
        await browser.fill(field.ref, "long enough text to require multiple input chunks")
    assert await evaluate(browser,"document.getElementById('outside').value") == ""
    await evaluate(browser,"document.getElementById('cross').style.display='none'")
    with pytest.raises(HandsError) as error:
        await browser.click(button.ref)
    assert not error.value.attempted
