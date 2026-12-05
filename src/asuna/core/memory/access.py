"""Shared sensitivity gate; retrieval channels cannot grant authority."""
from asuna.core.memory.models import AccessIntent, Sensitivity

ALLOWED_SENSITIVITIES = {
    AccessIntent.AMBIENT: (Sensitivity.EVERYDAY, Sensitivity.PERSONAL),
    AccessIntent.DIRECT_QUERY: (
        Sensitivity.EVERYDAY, Sensitivity.PERSONAL, Sensitivity.PRIVATE),
    AccessIntent.DIRECT_QUERY_CONFIRMED: tuple(Sensitivity),
}
