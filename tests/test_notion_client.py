"""Exercise the pinned official SDK's wire models, including errors/redaction."""
import logging

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from asuna.config.notion import NotionSettings
from asuna.notion.client import NotionClient, _PrivateDiagnostic
from asuna.notion.errors import NotionError


class Session:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def list_tools(self):
        return ListToolsResult.model_validate({'tools': [{'name': 'notion-fetch',
            'inputSchema': {'type': 'object', 'properties': {'id': {'type': 'string'}},
                            'required': ['id'], 'additionalProperties': False}}]})

    async def call_tool(self, tool, arguments):
        self.calls.append((tool, arguments))
        return self.result


@pytest.mark.parametrize('structured', [True, False])
async def test_official_sdk_wire_fields_are_read_and_validated(structured):
    payload = {'id': 'synthetic', 'title': 'Test'}
    wire = {'content': [{'type': 'text', 'text': '{"id":"synthetic","title":"Test"}'}],
            'isError': False}
    if structured:
        wire['structuredContent'] = payload
    session = Session(CallToolResult.model_validate(wire))
    client = NotionClient(None, NotionSettings())
    assert await client._call(session, 'notion-fetch', {'id': 'synthetic'}) == payload
    assert session.calls == [('notion-fetch', {'id': 'synthetic'})]


async def test_remote_error_never_returns_a_success_payload():
    session = Session(CallToolResult.model_validate({'isError': True,
        'content': [{'type': 'text', 'text': 'PRIVATE_REMOTE_DETAIL'}]}))
    with pytest.raises(NotionError) as exc:
        await NotionClient(None, NotionSettings())._call(session, 'notion-fetch', {'id': 'synthetic'})
    assert 'PRIVATE_REMOTE_DETAIL' not in str(exc.value)


async def test_schema_failure_prevents_remote_call():
    import jsonschema
    session = Session(CallToolResult(content=[]))
    with pytest.raises(jsonschema.ValidationError):
        await NotionClient(None, NotionSettings())._call(session, 'notion-fetch', {'wrong': 'synthetic'})
    assert not session.calls


def test_sdk_diagnostics_remove_payload_and_exception_text():
    record = logging.LogRecord('mcp.client.auth.oauth2', logging.ERROR, '', 1,
        'Token %s', ('SYNTHETIC_SECRET',), (ValueError, ValueError('PRIVATE'), None))
    record.exc_text = 'PRIVATE traceback'
    record.stack_info = 'PRIVATE stack'
    assert _PrivateDiagnostic().filter(record)
    assert 'SYNTHETIC_SECRET' not in record.getMessage()
    assert record.exc_info is record.exc_text is record.stack_info is None
