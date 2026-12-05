class NotionError(RuntimeError):
    """User-safe failure; never include remote response bodies or credentials."""


class NotionReconnectRequired(NotionError):
    def __init__(self):
        super().__init__('Conecta Notion para guardar tus apuntes allí.')
