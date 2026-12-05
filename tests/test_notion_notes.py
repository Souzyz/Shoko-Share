import asyncio
import json
from uuid import uuid4

import pytest

from asuna.config.notion import NotionSettings
from asuna.notion.auth import NotionTokenStorage
from asuna.notion.errors import NotionError
from asuna.notion.service import NotionNotesService, page_id
from asuna.storage.repos.notion_notes import NotionNotesRepo
from asuna.storage.repos.oauth_tokens import OAuthTokensRepo
from test_daily_routine import CRYPTO, db


class Tokens:
    async def connected(self):
        return True


class Remote:
    def __init__(self):
        self.creates = 0
        self.pages = {}
        self.lose_response = False
        self.corrupt = False
        self.started = asyncio.Event()
        self.release = None

    async def call(self, name, args):
        if name == 'notion-create-pages':
            self.creates += 1
            ident = str(uuid4())
            note = args['pages'][0]
            self.pages[ident] = {'id': ident, 'title': note['properties']['title'], 'content': note['content']}
            self.started.set()
            if self.release:
                await self.release.wait()
            if self.lose_response:
                raise OSError('synthetic lost response')
            return {'pages': [{'id': ident}]}
        result = dict(self.pages.get(args['id'], {'id': args['id'], 'title': 'Parent'}))
        if self.corrupt:
            result['content'] = 'WRONG BODY'
        return result


def service(db, remote, owner='synthetic'):
    return NotionNotesService(NotionNotesRepo(db), CRYPTO, remote, Tokens(),
                              owner_id=owner, settings=NotionSettings())


async def draft(svc, request=None, body='## Apuntes\nLa mitocondria aporta energía.\nFuente: biología, página 2.'):
    return await svc.prepare(request or uuid4().hex, title='Energía celular', markdown=body, source_id='study:s1:d1:p2')


async def test_preview_is_encrypted_and_only_confirmation_creates_then_verifies(db):
    remote = Remote()
    svc = service(db, remote)
    preview = await draft(svc)
    assert remote.creates == 0 and preview.stage == 'draft'
    raw = await db.fetch_one('SELECT payload_ciphertext FROM notion_notes')
    assert 'mitocondria'.encode() not in raw[0]
    with pytest.raises(NotionError):
        await svc.publish(preview.request_id, 'old-token')
    receipt = await svc.publish(preview.request_id, preview.review_token)
    assert receipt.status == 'verified' and receipt.url
    assert remote.creates == 1
    restarted = service(db, remote)
    again = await restarted.publish(preview.request_id, preview.review_token)
    assert again == receipt and remote.creates == 1
    remote.pages.pop(receipt.page_id)
    assert (await restarted.publish(preview.request_id, preview.review_token)).status == 'unverified'
    assert remote.creates == 1


async def test_concurrent_instances_claim_one_create(db):
    remote = Remote()
    svc = service(db, remote)
    preview = await draft(svc)
    remote.release = asyncio.Event()
    first = asyncio.create_task(svc.publish(preview.request_id, preview.review_token))
    await remote.started.wait()
    other = await service(db, remote).publish(preview.request_id, preview.review_token)
    assert other.status == 'uncertain' and remote.creates == 1
    remote.release.set()
    assert (await first).status == 'verified'


async def test_lost_response_never_recreates_and_manual_receipt_checks_content(db):
    remote = Remote()
    svc = service(db, remote)
    preview = await draft(svc)
    remote.lose_response = True
    assert (await svc.publish(preview.request_id, preview.review_token)).status == 'uncertain'
    assert (await service(db, remote).publish(preview.request_id, preview.review_token)).status == 'uncertain'
    assert remote.creates == 1
    correct = next(iter(remote.pages))
    wrong = str(uuid4())
    assert (await svc.recover(preview.request_id, wrong)).status == 'unverified'
    assert (await svc.recover(preview.request_id, correct)).status == 'verified'
    assert remote.creates == 1


async def test_cancel_after_remote_creation_keeps_claim(db):
    remote = Remote()
    svc = service(db, remote)
    preview = await draft(svc)
    remote.release = asyncio.Event()
    task = asyncio.create_task(svc.publish(preview.request_id, preview.review_token))
    await remote.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await service(db, remote).publish(preview.request_id, preview.review_token)).status == 'uncertain'
    assert remote.creates == 1


async def test_bad_readback_cannot_claim_success_and_reused_draft_is_immutable(db):
    remote = Remote()
    svc = service(db, remote)
    preview = await draft(svc)
    with pytest.raises(NotionError):
        await draft(svc, preview.request_id, 'Different contents')
    remote.corrupt = True
    receipt = await svc.publish(preview.request_id, preview.review_token)
    assert receipt.status == 'unverified'
    remote.corrupt = False
    assert (await svc.publish(preview.request_id, preview.review_token)).status == 'verified'
    with pytest.raises(NotionError):
        await service(db, remote, 'another-owner').publish(preview.request_id, preview.review_token)


async def test_tokens_remain_encrypted_and_expiry_does_not_restart(db):
    from mcp.shared.auth import OAuthToken
    clock = [1000]
    repo = OAuthTokensRepo(db)
    store = NotionTokenStorage(repo, CRYPTO, 'one', clock=lambda: clock[0])
    await store.set_tokens(OAuthToken(access_token='SYNTHETIC-SECRET', refresh_token='SYNTHETIC-REFRESH', expires_in=60))
    clock[0] = 1030
    assert (await store.get_tokens()).expires_in == 30
    clock[0] = 1100
    assert (await store.get_tokens()).expires_in == 0
    assert await NotionTokenStorage(repo, CRYPTO, 'two').get_tokens() is None
    for row in await db.fetch_all('SELECT ciphertext FROM oauth_tokens'):
        assert b'SYNTHETIC-SECRET' not in row[0]
    await store.clear()
    assert not await store.connected()


async def test_markdown_import_title_does_not_consume_reviewed_heading(db):
    class NotionImport(Remote):
        async def call(self, name, args):
            result = await super().call(name, args)
            if name == 'notion-create-pages':
                # Some real MCP imports consume an initial H1 as metadata.
                # The reviewed heading must survive that behavior.
                for item in self.pages.values():
                    if item['content'].startswith('# '):
                        item['content'] = item['content'].split('\n', 1)[1]
            return result
    remote = NotionImport()
    svc = service(db, remote)
    body = '# Encabezado que debe conservarse\n\nTexto revisado con una fuente.'
    preview = await draft(svc, body=body)
    receipt = await svc.publish(preview.request_id, preview.review_token)
    assert receipt.status == 'verified'
    assert ('#' + body) in remote.pages[receipt.page_id]['content']
    assert remote.pages[receipt.page_id]['content'].startswith('## Encabezado')
    assert 'Energía celular' not in remote.pages[receipt.page_id]['content']


def test_current_notion_app_url_is_accepted_for_recovery():
    ident = uuid4()
    assert page_id('https://app.notion.com/p/' + ident.hex + '?pvs=204') == str(ident)


@pytest.mark.parametrize('url', ['file:///secret', 'https://evil.test/' + 'a'*32, 'not-an-id'])
def test_parent_rejects_non_notion(url):
    with pytest.raises(NotionError):
        page_id(url)


async def test_loopback_callback_validates_state_and_closes_listener():
    from asuna.notion.client import LoopbackCallback
    async with LoopbackCallback(0) as callback:
        port = callback._server.sockets[0].getsockname()[1]
        callback.expected_state = 'expected'
        async def get(state):
            reader, writer = await asyncio.open_connection('127.0.0.1', port)
            writer.write(f'GET /notion/oauth?code=fake-code&state={state} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n'.encode())
            await writer.drain()
            data = await reader.read()
            writer.close()
            await writer.wait_closed()
            return data
        assert b'400' in await get('wrong')
        assert not callback._result.done()
        assert b'200' in await get('expected')
        assert (await callback.receive()).code == 'fake-code'
    with pytest.raises(OSError):
        await asyncio.open_connection('127.0.0.1', port)
