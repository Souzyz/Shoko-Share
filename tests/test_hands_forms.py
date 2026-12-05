"""Formularios explícitos, comprobación de valores y rechazo de ambigüedad."""
from __future__ import annotations

import pytest

from asuna.hands.forms import parse_form
from asuna.hands.models import TaskState
from asuna.hands.ports import WebActionResult, WebElement, WebSnapshot
from hands_fakes import FakeBrowser
from test_hands_service import db  # noqa: F401
from test_hands_tasks import build, run_request


class FormBrowser(FakeBrowser):
    def __init__(self, *, duplicate=False, reset=False):
        super().__init__()
        self.values = {"Nombre": "", "Mensaje": ""}
        self.fills = []
        self.duplicate = duplicate
        self.reset = reset
        self.epoch = 0
        self.refs = {}

    async def snapshot(self, **kwargs):
        self.epoch += 1
        if self.reset and len(self.fills) == 2:
            self.values["Nombre"] = "cambió"
        elements = []
        self.refs = {}
        for i, (label, value) in enumerate(self.values.items(), 1):
            ref = f"w{self.epoch}.{i}"
            self.refs[ref] = label
            elements.append(WebElement(ref, "textbox", label, editable=True, value=value))
        if self.duplicate:
            elements.append(WebElement(f"w{self.epoch}.3", "textbox", "Nombre", editable=True, value=""))
        return WebSnapshot(self.page, tuple(elements))

    async def fill(self, ref, text, **kwargs):
        assert ref in self.refs  # refs renovadas al observar el segundo campo
        self.fills.append((self.refs[ref], text))
        self.values[self.refs[ref]] = text
        return WebActionResult(self.page, value=text)


@pytest.mark.parametrize("text", [
    'Llena el formulario en https://example.org con Nombre="el usuario"; Mensaje="hola" y envíalo',
    'Llena el formulario en https://example.org con Nombre="el usuario"; Nombre="otro"',
    'Llena el formulario en https://user:password@example.org con Nombre="el usuario"',
    'Llena el formulario en https://example.org con mis datos',
    'Llena el formulario en https://[incorrecto con Nombre="el usuario"',
])
def test_ambiguous_or_extra_instructions_are_not_silently_accepted(text):
    assert parse_form(text) is None


@pytest.mark.parametrize("duplicate,reset,expected", [
    (False, False, TaskState.COMPLETED),
    (True, False, TaskState.FAILED),
    (False, True, TaskState.FAILED),
])
async def test_all_requested_fields_are_independently_checked(db, duplicate, reset, expected):
    browser = FormBrowser(duplicate=duplicate, reset=reset)
    service, cap = build(db)
    service.ports.browser = browser
    try:
        snap, _ = await run_request(cap, service,
            'Llena el formulario en https://example.org/contacto con Nombre="el usuario"; Mensaje="Hola y adiós"')
        assert snap.state is expected, snap.report
        assert "click" not in browser.calls
        assert not any(policy for policy in browser.policies)
        if duplicate:
            assert not browser.fills
        else:
            assert browser.fills == [("Nombre", "el usuario"), ("Mensaje", "Hola y adiós")]
            assert sum(s.tool == "browser.snapshot" for s in snap.steps) == 3
        if not duplicate and not reset:
            assert "2 campo(s)" in snap.report
    finally:
        await service.aclose()
