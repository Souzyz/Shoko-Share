"""Academic 'puntos clave' is not a credential assignment; secrets still are."""
import pytest

from asuna.core.session import InvalidTurnError, SessionService
from asuna.security.redaction import contains_secret_material, Redactor, REDACTED
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.session_state import SessionStateRepo


NOTES = ('Basándome únicamente en el fragmento disponible, aquí tienes los puntos clave:\n\n'
         '**Conceptos principales:**\n'
         '* La Ley de Ohm relaciona voltaje, corriente y resistencia: V = I × R.\n'
         '* Una corriente de 2 amperios con 4 ohms produce 8 volts.\n\n'
         '### Páginas consultadas del PDF\nfisica-ficticia.pdf · páginas 1 de 4.')


@pytest.mark.parametrize('heading', ['puntos clave', 'Conceptos clave', 'IDEAS CLAVE', 'palabras\tclave'])
@pytest.mark.parametrize('body', [' voltaje y corriente.', '\n\n**Conceptos principales:**\nVoltaje y corriente.'])
def test_descriptive_key_points_are_not_credentials(heading, body):
    assert not contains_secret_material(heading + ':' + body)


@pytest.mark.parametrize('text', [
    'clave: valor-secreto', 'mi clave:\nvalor-secreto', 'contraseña:\nvalor-secreto',
    'token: valor-secreto', 'api_key=valor-secreto', 'password: valor-secreto',
    'Authorization: Bearer ValorDePrueba', 'puntos clave = valor-secreto',
    'puntos clave: ciencia.\nclave: valor-secreto',
    'puntos clave: ciencia.\ntoken: valor-secreto',
    'puntos clave: token=valor-secreto',
    'ideas clave: contraseña:valor-secreto',
    'puntos clave: sk-EjemploFicticio12345',
    'palabras clave: gAAAAABlTokenFicticio123456789',
    'conceptos clave: AIzaEjemploFicticio123456789',
    'puntos\nclave: valor-secreto',
])
def test_credential_labels_and_later_credentials_still_block(text):
    assert contains_secret_material(text)


def test_registered_secret_always_wins_and_logging_stays_conservative():
    assert contains_secret_material('puntos clave: SECRETO-CONOCIDO', ('SECRETO-CONOCIDO',))
    assert contains_secret_material('ideas clave: ' + 'A' * 43 + '=')
    assert REDACTED in Redactor().redact('puntos clave: dato')


async def test_notes_exchange_persists_exactly_but_secret_exchange_is_atomic(tmp_path):
    db = Database(tmp_path / 'synthetic.sqlite')
    try:
        await apply_migrations(db)
        service = SessionService(SessionStateRepo(db))
        await service.append_exchange('notes', 'Prepara apuntes de la página.', NOTES)
        reopened = SessionService(SessionStateRepo(db))
        saved = await reopened.load('notes')
        assert [turn.role for turn in saved.turns] == ['user', 'assistant']
        assert saved.turns[-1].content == NOTES
        with pytest.raises(InvalidTurnError):
            await service.append_exchange('notes', 'Otra pregunta', NOTES + '\nclave: valor-secreto')
        assert (await reopened.load('notes')) == saved
    finally:
        await db.close()
