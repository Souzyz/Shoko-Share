"""Reviewed notes, exactly one create attempt, and independent remote readback."""
import asyncio
import hashlib
import json
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import UUID

from asuna.notion.errors import NotionError
from asuna.storage.repos.notion_notes import NotionNoteRow


def page_id(value):
    if not value:
        return None
    try:
        if '://' in value:
            parsed = urlsplit(value)
            if parsed.scheme != 'https' or parsed.hostname not in ('www.notion.so', 'notion.so', 'www.notion.com', 'notion.com', 'app.notion.com'):
                raise ValueError
            value = parsed.path.rsplit('/', 1)[-1][-36:]
            match = re.search(r'[a-fA-F0-9]{32}$', value)
            if match:
                value = match.group()
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise NotionError('Usa el enlace o identificador de una página de Notion.') from None


def _normalized(value):
    """Compare presentation without folding units, operators or word boundaries.

    NFC only joins canonically equivalent accents; NFKC would turn x² into x2.
    Notion removes empty prose lines during Markdown import. Keep line breaks
    (and every other character) in literal-looking content rather than guessing
    whether whitespace in code, a table or a formula is insignificant.
    """
    value = unicodedata.normalize('NFC', value.replace('\r\n', '\n').replace('\r', '\n')).strip('\n')
    literal = ('`' in value or '$' in value or '|' in value
               or '\\[' in value or '\\(' in value
               or re.search(r'<(?:pre|code|script|style|textarea)\b', value, re.IGNORECASE)
               or re.search(r'(?m)^(?: {4}|\t| {0,3}~{3,})', value))
    return value if literal else '\n'.join(line for line in value.split('\n') if line != '')


def _readback_body(actual):
    """Only accept explicit page content, never a match in unrelated metadata."""
    if not isinstance(actual, dict) or actual.get('truncated', False):
        return None
    content = actual.get('content')
    if isinstance(content, str):
        return content
    text = actual.get('text')
    if not isinstance(text, str):
        return None
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    # This is the observed Notion MCP page envelope, not arbitrary HTML. An
    # ambiguous delimiter (even a literal one in the note) remains unverified.
    if text.count('<content>') != 1 or text.count('</content>') != 1:
        return None
    match = re.search(r'(?:^|\n)<content>\n(.*?)\n</content>(?:\n|$)', text, re.DOTALL)
    return match.group(1) if match else None


@dataclass(frozen=True)
class NotePreview:
    request_id: str
    review_token: str = field(repr=False)
    title: str = field(repr=False)
    markdown: str = field(repr=False)
    parent_id: str | None
    stage: str
    page_id: str | None = None


@dataclass(frozen=True)
class NoteReceipt:
    request_id: str
    status: str
    page_id: str | None = None
    url: str | None = None


class NotionNotesService:
    def __init__(self, repo, crypto, client, storage, *, owner_id, settings):
        self._repo, self._crypto, self._client, self._storage = repo, crypto, client, storage
        self._owner, self._settings = owner_id, settings
        self._lock = asyncio.Lock()

    def _seal(self, request, version, stage, data):
        content = json.dumps(dict(owner=self._owner, request=request, version=version, stage=stage, data=data),
                             ensure_ascii=False, separators=(',', ':')).encode()
        return NotionNoteRow(self._owner, request, version, stage, self._crypto.encrypt(content))

    def _open(self, row):
        try:
            value = json.loads(self._crypto.decrypt(row.payload))
            if (value['owner'], value['request'], value['version'], value['stage']) != (
                    self._owner, row.request_id, row.version, row.stage):
                raise ValueError
            return value['data']
        except Exception:
            raise NotionError('No pude comprobar el apunte guardado de forma segura.') from None

    async def _change(self, row, stage, data):
        updated = self._seal(row.request_id, row.version + 1, stage, data)
        if not await self._repo.advance(updated, expected_version=row.version):
            raise NotionError('El estado del apunte cambió. Revisa el resultado antes de continuar.')
        return updated

    async def connected(self):
        return await self._storage.connected()

    async def connect(self, opener):
        # Do not return identity/email to the model or persist unrelated profile fields.
        await self._client.connect(opener)
        return await self.connected()

    async def disconnect(self):
        async with self._lock:
            await self._storage.clear()

    async def prepare(self, request_id, *, title, markdown, source_id, parent=None):
        if not re.fullmatch(r'[a-f0-9]{32}', request_id):
            raise NotionError('La referencia del apunte no es válida.')
        title = title.strip()
        if not title or len(title) > 160 or not markdown.strip() or len(markdown) > self._settings.max_note_chars:
            raise NotionError('El apunte necesita un título y un contenido dentro del límite permitido.')
        if not source_id or len(source_id) > 250:
            raise NotionError('Falta la procedencia del apunte.')
        parent = page_id(parent)
        identity = dict(title=title, markdown=markdown, parent=parent, source_id=source_id)
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        data = dict(**identity, fingerprint=fingerprint, review_token=secrets.token_urlsafe(24), page_id=None)
        async with self._lock:
            await self._repo.create(self._seal(request_id, 1, 'draft', data))
            row = await self._repo.get(self._owner, request_id)
            data = self._open(row)
            if not secrets.compare_digest(data['fingerprint'], fingerprint):
                raise NotionError('Ese apunte ya tiene otro contenido. Prepara una nueva revisión.')
            return NotePreview(request_id, data['review_token'], data['title'], data['markdown'],
                               data['parent'], row.stage, data['page_id'])

    @staticmethod
    def _marker(request_id):
        return 'Referencia Shoko: SHOKO-' + request_id

    def _content(self, data, request_id):
        # The page already has a title. An initial body H1 may be consumed as
        # import metadata; demote only that heading, preserving its full text.
        # Do not inject another copy of the title into the reviewed note.
        markdown = re.sub(r'\A((?:[ \t]*(?:\r\n|\r|\n))* {0,3})#(?=[ \t])',
                          r'\g<1>##', data['markdown'], count=1)
        return markdown + '\n\n---\n' + self._marker(request_id)

    async def publish(self, request_id, review_token):
        async with self._lock:
            row = await self._repo.get(self._owner, request_id)
            if row is None:
                raise NotionError('Prepara el apunte antes de guardarlo en Notion.')
            data = self._open(row)
            if not secrets.compare_digest(data['review_token'], review_token):
                raise NotionError('Revisa y confirma la vista actual del apunte.')
            if row.stage != 'draft':
                return await self._verify(row, data) if data['page_id'] else NoteReceipt(request_id, 'uncertain')
            if not await self.connected():
                raise NotionError('Conecta Notion y después confirma el apunte.')
            # Reading the chosen parent is safe before claiming the only create.
            if data['parent']:
                await self._client.call('notion-fetch', {'id': data['parent']})
            row = await self._change(row, 'sending', data)
            arguments = {'pages': [{'properties': {'title': data['title']},
                'content': self._content(data, request_id)}], 'allow_async': False}
            if data['parent']:
                arguments['parent'] = {'page_id': data['parent']}
            else:
                arguments['creation_mode'] = 'draft'
            try:
                result = await self._client.call('notion-create-pages', arguments)
                pages = result.get('pages', [])
                if len(pages) != 1:
                    raise NotionError('Notion no devolvió una página única que pueda comprobar.')
                data['page_id'] = page_id(pages[0].get('id') or pages[0].get('url'))
                if not data['page_id']:
                    raise NotionError('Notion no devolvió la referencia del apunte.')
                row = await self._change(row, 'uncertain', data)
                return await self._verify(row, data)
            except asyncio.CancelledError:
                # The persisted sending claim is intentionally durable on cancel.
                raise
            except Exception:
                # No blind retry, even if the response was lost after remote creation.
                return NoteReceipt(request_id, 'uncertain', data.get('page_id'))

    async def _verify(self, row, data):
        try:
            actual = await self._client.call('notion-fetch', {'id': data['page_id']})
            body = _readback_body(actual)
            title = actual.get('title') if isinstance(actual, dict) else None
            expected = data['markdown'] + '\n\n---\n' + self._marker(row.request_id)
            # Accept exactly the new import form or historical receipts from
            # before the initial-H1 fix. All retain the complete reviewed text;
            # arbitrary heading/format changes are not normalized away.
            legacy = '# ' + ' '.join(data['title'].splitlines()) + '\n\n' + expected
            bodies = {_normalized(expected), _normalized(legacy),
                      _normalized(self._content(data, row.request_id))}
            if (body is None or not isinstance(title, str)
                    or _normalized(body) not in bodies
                    or _normalized(title) != _normalized(data['title'])):
                return NoteReceipt(row.request_id, 'unverified', data['page_id'])
            if row.stage != 'verified':
                await self._change(row, 'verified', data)
            return NoteReceipt(row.request_id, 'verified', data['page_id'],
                               'https://www.notion.so/' + data['page_id'].replace('-', ''))
        except asyncio.CancelledError:
            raise
        except Exception:
            return NoteReceipt(row.request_id, 'unverified', data['page_id'])

    async def recover(self, request_id, recovered_page):
        """User-provided receipt after an uncertain write; only reads, never creates."""
        async with self._lock:
            row = await self._repo.get(self._owner, request_id)
            if row is None or row.stage == 'draft':
                raise NotionError('Ese apunte no tiene un envío pendiente de comprobar.')
            data = self._open(row)
            supplied = page_id(recovered_page)
            if data['page_id'] and data['page_id'] != supplied:
                raise NotionError('Ese enlace no corresponde al resultado guardado.')
            data['page_id'] = supplied
            # A wrong page must not poison the receipt: verify first.
            result = await self._verify(row, data)
            return result
