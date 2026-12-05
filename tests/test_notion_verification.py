"""Readback must preserve notation, source content and one remote create."""
import unicodedata

import pytest

from asuna.storage.repos.notion_notes import NotionNotesRepo
from test_notion_notes import Remote, db, draft, service


class ChangedReadback(Remote):
    def __init__(self, reviewed, returned):
        super().__init__()
        self.reviewed, self.returned = reviewed, returned
        self.changed = True

    async def call(self, name, args):
        result = await super().call(name, args)
        if name == 'notion-fetch' and 'content' in result and self.changed:
            result['content'] = result['content'].replace(self.reviewed, self.returned)
        return result


@pytest.mark.parametrize(('reviewed', 'returned'), [
    ('Resultado: x + y = 1.5.', 'Resultado: x - y = 1.5.'),
    ('Concentración: 1.5 mol/L.', 'Concentración: 15 mol/L.'),
    ('Condición: x < 3.', 'Condición: x > 3.'),
    ('Potencia: x².', 'Potencia: x2.'),
    ('Corriente: 3 mA.', 'Corriente: 3 MA.'),
    ('Palabras: a b.', 'Palabras: ab.'),
    ('Relación: a/b.', 'Relación: ab.'),
])
async def test_changed_meaning_stays_unverified_without_creating_again(db, reviewed, returned):
    remote = ChangedReadback(reviewed, returned)
    svc = service(db, remote)
    preview = await draft(svc, body='## Cálculo ficticio\n' + reviewed)
    result = await svc.publish(preview.request_id, preview.review_token)
    assert result.status == 'unverified'
    assert (await NotionNotesRepo(db).get('synthetic', preview.request_id)).stage != 'verified'
    # Recover/reopen only reads this existing page, even when it is altered.
    restarted = service(db, remote)
    assert (await restarted.recover(preview.request_id, result.page_id)).status == 'unverified'
    assert (await restarted.publish(preview.request_id, preview.review_token)).status == 'unverified'
    remote.changed = False
    assert (await restarted.recover(preview.request_id, result.page_id)).status == 'verified'
    assert remote.creates == 1


async def test_original_in_unrelated_metadata_does_not_mask_wrong_body(db):
    class Misleading(Remote):
        async def call(self, name, args):
            result = await super().call(name, args)
            if name == 'notion-fetch' and 'content' in result:
                result['unrelated_description'] = result['content']
                result['content'] = 'Otra página.\n' + result['content'].split('---\n')[-1]
            return result
    remote = Misleading()
    svc = service(db, remote)
    preview = await draft(svc)
    assert (await svc.publish(preview.request_id, preview.review_token)).status == 'unverified'
    assert remote.creates == 1


async def test_changed_title_does_not_match_title_repeated_in_body(db):
    class WrongTitle(Remote):
        async def call(self, name, args):
            result = await super().call(name, args)
            if name == 'notion-fetch':
                result['title'] = 'Un título distinto'
            return result
    remote = WrongTitle()
    svc = service(db, remote)
    preview = await draft(svc)
    assert (await svc.publish(preview.request_id, preview.review_token)).status == 'unverified'


async def test_complete_body_not_only_original_substring_is_checked(db):
    class AddedClaim(Remote):
        async def call(self, name, args):
            result = await super().call(name, args)
            if name == 'notion-fetch' and 'content' in result:
                result['content'] = result['content'].replace('\n---\n', '\nAfirmación que nadie revisó.\n---\n')
            return result
    remote = AddedClaim()
    svc = service(db, remote)
    preview = await draft(svc)
    assert (await svc.publish(preview.request_id, preview.review_token)).status == 'unverified'


async def test_observed_mcp_page_envelope_and_presentation_changes_are_verified(db):
    class McpPage(Remote):
        async def call(self, name, args):
            result = await super().call(name, args)
            if name == 'notion-fetch' and 'content' in result:
                content = result['content']
                if content.startswith('# '):
                    content = content.split('\n', 1)[1]
                content = unicodedata.normalize('NFD', content.replace('\n\n', '\n')).replace('\n', '\r\n')
                return {'metadata': {'type': 'page'}, 'title': result['title'],
                    'text': 'Here is the result of fetch.\n<page>\n<properties>{}</properties>\n<content>\n' +
                        content + '\n</content>\n</page>',
                    'verification': {'state': 'unverified'}}
            return result
    remote = McpPage()
    svc = service(db, remote)
    preview = await draft(svc, body='# Fórmula\n\nResultado: x + y = 1.5; x < 3.\n\nFuente: página 2.')
    assert (await svc.publish(preview.request_id, preview.review_token)).status == 'verified'
    assert remote.creates == 1


@pytest.mark.parametrize('retained_title', [False, True])
async def test_previously_created_receipts_still_verify_without_new_create(db, retained_title):
    remote = Remote()
    svc = service(db, remote)
    preview = await draft(svc, body='# Encabezado revisado\nTexto ficticio.')
    receipt = await svc.publish(preview.request_id, preview.review_token)
    old_body = preview.markdown + '\n\n---\n' + svc._marker(preview.request_id)
    if retained_title:
        old_body = '# ' + preview.title + '\n\n' + old_body
    remote.pages[receipt.page_id]['content'] = old_body
    assert (await service(db, remote).publish(preview.request_id, preview.review_token)).status == 'verified'
    assert remote.creates == 1


@pytest.mark.parametrize('body', [
    '```python\nvalue = """a\n\nb"""\n```',
    '$$\na + b\n\nc + d\n$$',
    '    literal = """a\n\n    b"""',
])
async def test_blank_lines_in_literal_blocks_are_not_discarded(db, body):
    remote = ChangedReadback(body, body.replace('\n\n', '\n'))
    svc = service(db, remote)
    preview = await draft(svc, body='## Literal ficticio\n' + body)
    assert (await svc.publish(preview.request_id, preview.review_token)).status == 'unverified'
    remote.changed = False
    assert (await svc.publish(preview.request_id, preview.review_token)).status == 'verified'
    assert remote.creates == 1


@pytest.mark.parametrize('shape', ['truncated', 'duplicate_content', 'missing_content'])
async def test_ambiguous_or_incomplete_remote_page_is_unverified(db, shape):
    class Malformed(Remote):
        async def call(self, name, args):
            result = await super().call(name, args)
            if name == 'notion-fetch' and 'content' in result:
                content = result.pop('content')
                result['text'] = '<content>\n' + content + '\n</content>'
                if shape == 'truncated':
                    result['truncated'] = True
                elif shape == 'duplicate_content':
                    result['text'] += '\n<content>\nDifferent body\n</content>'
                else:
                    result['text'] = content
            return result
    remote = Malformed()
    svc = service(db, remote)
    preview = await draft(svc)
    assert (await svc.publish(preview.request_id, preview.review_token)).status == 'unverified'
