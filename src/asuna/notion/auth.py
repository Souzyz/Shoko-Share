"""SDK token storage with owner binding, encryption and absolute expiry."""
import hashlib
import json
import time
from datetime import datetime, timezone

from asuna.notion.errors import NotionError
from asuna.storage.repos.oauth_tokens import OAuthTokenRow


class NotionTokenStorage:
    def __init__(self, repo, crypto, owner_id, *, clock=time.time):
        self._repo, self._crypto, self._owner, self._clock = repo, crypto, owner_id, clock
        self._prefix = 'notion-mcp:' + hashlib.sha256(owner_id.encode()).hexdigest() + ':'

    async def _get(self, kind):
        record = await self._repo.get(self._prefix + kind)
        if record is None:
            return None
        try:
            value = json.loads(self._crypto.decrypt(record.ciphertext))
            if value['owner'] != self._owner or value['kind'] != kind:
                raise ValueError
            return value['value']
        except Exception:
            raise NotionError('No pude leer la conexión de Notion de forma segura.') from None

    async def _set(self, kind, value):
        envelope = json.dumps({'owner': self._owner, 'kind': kind, 'value': value}, separators=(',', ':'))
        await self._repo.upsert(OAuthTokenRow(provider=self._prefix + kind,
            ciphertext=self._crypto.encrypt(envelope.encode()), scopes=[],
            updated_at=datetime.fromtimestamp(self._clock(), timezone.utc)))

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken
        value = await self._get('tokens')
        if value is None:
            return None
        token = value['token']
        if value['expires_at'] is not None:
            token['expires_in'] = max(0, int(value['expires_at'] - self._clock()))
        return OAuthToken.model_validate(token)

    async def set_tokens(self, tokens):
        await self._set('tokens', {'token': tokens.model_dump(mode='json'),
            'expires_at': self._clock() + tokens.expires_in if tokens.expires_in is not None else None})

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull
        value = await self._get('client')
        return OAuthClientInformationFull.model_validate(value) if value else None

    async def set_client_info(self, client_info):
        await self._set('client', client_info.model_dump(mode='json'))

    async def connected(self):
        return await self._get('tokens') is not None

    async def clear(self):
        await self._repo.delete(self._prefix + 'tokens')
        await self._repo.delete(self._prefix + 'client')
