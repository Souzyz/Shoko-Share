"""Multiple-tab behavior through the registry/executor and extension entrypoints."""
from pathlib import Path
import shutil
import subprocess

import pytest

from asuna.hands.executor import Executor, TaskContext
from asuna.hands.models import ActionRequest, HandsError, StepStatus, TaskScope
from asuna.hands.ports import PageInfo
from asuna.hands.tools import validate
from hands_fakes import FakeBrowser


class TabBrowser(FakeBrowser):
    def __init__(self):
        super().__init__()
        self.pages = {"user-1": PageInfo("user-1", "https://one.test/", "One", "n1"),
                      "user-2": PageInfo("user-2", "https://two.test/", "Two", "n2")}
        self.page = self.pages["user-1"]

    async def tabs(self):
        return tuple(self.pages.values())

    async def new_tab(self, url="about:blank"):
        self.page = PageInfo("new-3", url, "New", "n3")
        self.pages[self.page.tab_id] = self.page
        self.calls.append("new")
        return self.page

    async def switch_tab(self, tab_id):
        self.calls.append(("switch", tab_id))
        self.page = self.pages[tab_id]
        return self.page

    async def close_tab(self, tab_id):
        self.calls.append(("close", tab_id))
        return self.pages.pop(tab_id, None) is not None


async def invoke(executor, ctx, tool, **params):
    spec, args = validate(ActionRequest(tool=tool, params=params))
    return await executor.execute(ctx, spec, args)


async def test_registered_actions_list_switch_create_and_close_only_task_tabs():
    port = TabBrowser()
    executor = Executor(browser=port)
    ctx = TaskContext("fixture", TaskScope(routes=("browser",)))
    listing = await invoke(executor, ctx, "browser.tabs")
    assert listing.status is StepStatus.OBSERVED
    assert [p["tab"] for p in listing.observation["tabs"]] == ["t1", "t2"]
    switched = await invoke(executor, ctx, "browser.switch_tab", tab="t2")
    assert switched.status is StepStatus.VERIFIED and port.page.tab_id == "user-2"
    created = await invoke(executor, ctx, "browser.new_tab", url="https://new.test/")
    assert created.status is StepStatus.VERIFIED and created.observation["tab"] == "t3"
    with pytest.raises(HandsError):
        await invoke(executor, ctx, "browser.close_tab", tab="t1")
    with pytest.raises(HandsError):
        await invoke(executor, ctx, "browser.switch_tab", tab="t9")
    assert (await invoke(executor, ctx, "browser.close_tab", tab="t3")).status is StepStatus.VERIFIED
    assert list(port.pages) == ["user-1", "user-2"]
    assert port.calls == [("switch", "user-2"), "new", ("close", "new-3")]


def test_shipped_extension_public_message_contract():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required to execute extension contract")
    run = subprocess.run([node, "--test", str(Path(__file__).with_name("browser_extension_contract.cjs"))],
                         capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stdout + run.stderr
