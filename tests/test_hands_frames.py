from dataclasses import replace
from types import SimpleNamespace

import pytest

from asuna.hands.cdp.frames import inventory, MAX_FRAMES
from asuna.hands.executor import compact_web
from asuna.hands.models import ActionRequest, TaskScope, Workspace
from asuna.hands.policy import HandsPolicy, PolicyContext
from asuna.hands.ports import PageInfo, WebElement, WebSnapshot
from asuna.hands.tools import validate


def upload_decision(element, approvals=()):
    scope = TaskScope(routes=("browser", "files"), workspaces=(Workspace(kind="folder",root=r"C:\fixture"),), approvals=approvals)
    request = ActionRequest(tool="browser.upload", params={"element":element.ref,"workspace":1,
        "path":"fixture.txt","expected_sha256":"a"*64})
    spec, params = validate(request)
    return HandsPolicy().check(request, spec, params, PolicyContext(scope=scope,web_element=element,
        extra={"page_url":"https://parent.test/form"}))


def test_upload_approval_names_and_binds_actual_child_origin():
    element = WebElement("w1.1","button","Choose file",input_type="file",
                         frame_id="f",frame_origin="https://child.test")
    decision = upload_decision(element)
    assert decision.verdict == "escalate" and "https://child.test" in decision.reason
    assert "https://parent.test" not in decision.reason
    assert upload_decision(element,(decision.grant,)).allowed
    assert upload_decision(replace(element,frame_origin="https://other.test"),(decision.grant,)).verdict == "escalate"
    assert upload_decision(replace(element,frame_origin="://")).verdict == "deny"
    assert upload_decision(replace(element,frame_origin="")).verdict == "deny"
    root = replace(element,frame_id="",frame_origin="")
    assert "https://parent.test" in upload_decision(root).reason
    snap = WebSnapshot(PageInfo("tab","https://parent.test","Parent","n"),(element,))
    assert compact_web(snap)[0]["frame_origin"] == "https://child.test"


def node(fid, parent=None):
    return {"frame":{"id":fid,"loaderId":"n-"+fid,"parentId":parent,
                     "url":"https://example.test/"+fid,"securityOrigin":"https://example.test"}}


async def test_inventory_never_queries_an_unrelated_tab_or_its_child():
    calls = []
    trees = {"root":node("r"), "child":node("c","r"), "orphan":node("o","foreign")}
    async def call(method, *, session_id, **_):
        calls.append(session_id)
        return {"frameTree":trees[session_id]}
    async def ready(_): pass
    browser = SimpleNamespace(_sessions={s.session_id:s for s in (
        SimpleNamespace(session_id="child",type="iframe",parent="root"),
        SimpleNamespace(session_id="orphan",type="iframe",parent="root"),
        SimpleNamespace(session_id="private",type="page",parent=None),
        SimpleNamespace(session_id="private-child",type="iframe",parent="private"))},
        _require_conn=lambda:SimpleNamespace(call=call),_ready_session=ready,_enable_page=ready)
    frames = await inventory(browser,"root")
    assert {f.id for f in frames.items} == {"r","c"}
    assert frames.truncated
    assert set(calls) == {"root","child","orphan"}


async def test_frame_inventory_is_bounded_for_large_pages():
    root=node("root");root["childFrames"]=[node(str(i),"root") for i in range(1000)]
    async def call(*_, **__): return {"frameTree":root}
    browser=SimpleNamespace(_sessions={},_require_conn=lambda:SimpleNamespace(call=call))
    frames=await inventory(browser,"selected")
    assert len(frames.items) == MAX_FRAMES and frames.truncated
