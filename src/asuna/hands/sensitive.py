"""Archivos cuyo CONTENIDO nunca entra en Manos (credenciales y llaves).

Una sola regla para la política (leer, editar, escribir) y para la búsqueda
de contenido de la ruta de archivos: un `.env` o una llave privada puede
aparecer en un listado por su nombre, pero ni se abre, ni se busca dentro,
ni su texto llega al planificador.
"""

from __future__ import annotations

import re

SECRET_FILE = re.compile(
    r"(^|/)(\.env(\..*)?|.*\.pem|.*\.key|.*\.pfx|.*\.p12|.*\.kdbx|id_rsa.*|id_ed25519.*|id_ecdsa.*|"
    r"credentials(\.json)?|secrets?\.(json|ya?ml|toml)|\.npmrc|\.pypirc|\.netrc|_netrc|"
    r"\.git-credentials|\.dockercfg|\.docker/config\.json|\.aws/credentials|\.ssh/.*)$",
    re.IGNORECASE,
)


def is_secret_file(rel: str) -> bool:
    """¿`rel` (relativa a un espacio, con / o \\) es un archivo de credenciales?"""
    norm = rel.replace("\\", "/").strip("/")
    return bool(norm) and SECRET_FILE.search(norm) is not None
