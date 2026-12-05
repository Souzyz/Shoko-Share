"""Recuperación de recuerdos: léxica y, si se inyecta, semántica local cifrada.
El canal léxico sigue funcionando sin modelo semántico. Puertas de
sensibilidad tipadas: una coincidencia de términos JAMÁS basta para
private/highly_sensitive. highly_sensitive no se descifra sin
`direct_query_confirmed`. Si no hay coincidencia suficiente → contexto
vacío (nunca toda la memoria como fallback).

M2-C · relacionados de un salto. Si la recuperación tiene lector de enlaces,
DESPUÉS de la selección directa puede incorporar recuerdos
relacionados con los directos seleccionados por enlaces explícitos, íntegros
y vigentes: un salto, sin recursión, como mucho `RELATED_LINKS_PER_DIRECT`
enlaces por directo (`LIMIT` en SQL), con las mismas puertas, el mismo cupo y
el mismo presupuesto. La relación no concede permisos. Sin directos, sin cupo
o sin presupuesto no hay ninguna consulta de expansión, y nunca se recorre el
grafo como alternativa. La instantánea de la expansión
(`LinkExpansionReader.snapshot`) revalida además todos los directos: el que
se olvidó, se corrigió o dejó de estar autorizado se retira con sus
relacionados (decisión del usuario, excepción a la conservación de M1). La frontera
final es la segunda lectura de la revisión de invalidación en
`ConversationService`, que protege también los caminos sin instantánea.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from asuna.core.context_assembler import select_memory_block
from asuna.core.memory.access import ALLOWED_SENSITIVITIES
from asuna.core.memory.canonicalize import extract_terms
from asuna.core.memory.envelope import MemoryEnvelopeCrypto, MemoryEnvelopeError
from asuna.core.memory.link_payload import LinkPayloadVerifier, motivo_de_vigencia
from asuna.core.memory.models import (
    AMBIENT_SENSITIVITIES,
    MEMORY_ID_PATTERN,
    CategoryGeneral,
    LinkIntegrityError,
    LinkKind,
    MemoryAccessContext,
    MemoryClass,
    MemoryLinkEnvelope,
    ProvenanceKind,
    RelatedMemory,
    RelatedVia,
    RetrievedMemory,
    Sensitivity,
)
from asuna.core.memory.semantic import MemorySemanticRetrieval
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import DOMAIN_SEARCH, KeyedDigest
from asuna.storage.repos.memories import MemoriesRepo, MemoryRow
from asuna.storage.repos.memory_link_expansion import (
    DiscoveredLink,
    LinkExpansionReader,
    SnapshotCandidate,
    SnapshotDirect,
)

logger = logging.getLogger(__name__)

# Sensibilidades permitidas por intención de acceso.
_ALLOWED = ALLOWED_SENSITIVITIES

# Contrato M2-A § 4: como mucho ocho enlaces activos por directo, en SQL.
RELATED_LINKS_PER_DIRECT = 8
# Un relacionado (y un directo desde el que se expande) nunca pasa de lo
# ambiental, sea cual sea la intención del turno. Es independiente, a
# propósito, de la política de CREACIÓN de enlaces (P2,
# `links.LINKABLE_SENSITIVITIES`): ampliar un día qué se puede relacionar no
# amplía lo que entra por un salto.
RELATED_SENSITIVITIES: tuple[Sensitivity, ...] = tuple(AMBIENT_SENSITIVITIES)
_ID_INTERNO = re.compile(MEMORY_ID_PATTERN)
# Para la sonda de presupuesto: la clase de nombre más corto (cota inferior).
_CLASE_MAS_CORTA = min(MemoryClass, key=lambda clase: len(clase.value))


@dataclass(frozen=True)
class _Candidato:
    directo: MemoryRow
    enlace: DiscoveredLink
    carga: MemoryLinkEnvelope
    otro_id: str


class MemoryRetrievalService:
    def __init__(
        self,
        memories: MemoriesRepo,
        crypto: FieldCrypto,
        digest: KeyedDigest,
        *,
        max_retrieved: int = 6,
        max_retrieval_chars: int = 1500,
        links: LinkExpansionReader | None = None,
        semantic: MemorySemanticRetrieval | None = None,
    ) -> None:
        self._memories = memories
        self._envelope = MemoryEnvelopeCrypto(crypto)
        self._digest = digest
        self._max = max_retrieved
        self._budget = max_retrieval_chars
        self._semantic = semantic
        # M2-C: sin lector, la recuperación es M1 exactamente (cero consultas
        # sobre enlaces). Con él, la carga se abre con la MISMA interpretación
        # que usa el servicio de enlaces.
        self._links = links
        self._verifier = None if links is None else LinkPayloadVerifier(crypto, digest)

    def _term_hmacs(self, owner_id: str, text: str) -> tuple[bytes, ...]:
        return tuple(
            self._digest.digest(DOMAIN_SEARCH, owner_id, "", term)
            for term in extract_terms(text)
        )

    async def retrieve(
        self, context: MemoryAccessContext, query_text: str
    ) -> tuple[RetrievedMemory, ...]:
        """Recupera recuerdos activos que emparejan términos de la consulta,
        respetando la puerta de sensibilidad. Descifra SOLO las filas cuya
        sensibilidad pasa la puerta (highly_sensitive nunca bajo ambient).
        Con lector de enlaces, después añade relacionados (M2-C)."""
        terms = self._term_hmacs(context.owner_id, query_text)
        if not terms and self._semantic is None:
            return ()
        allowed = _ALLOWED[context.access_intent]
        # M1-A: la puerta de sensibilidad y la categoría pedida se aplican en
        # SQL, antes del límite de candidatos, para que una fila que no puede
        # recuperarse no desplace a una permitida. El cupo, el orden total y
        # el presupuesto no cambian. Lo que NO se garantiza: una fila que sí
        # pasa los filtros pero no cabe en el presupuesto, o cuyo sobre está
        # roto, sigue ocupando cupo.
        rows = await self._memories.find_active_by_terms(
            context.owner_id, terms, limit=self._max * 4,
            sensitivities=tuple(s.value for s in allowed),
            category_general=(
                None if context.requested_category is None
                else context.requested_category.value
            ),
        )
        if self._semantic is not None:
            semantic = await self._semantic.search(context, query_text, limit=self._max * 4)
            if semantic is not None:
                # A measured semantic score can reject lexical coincidences on
                # common words. Unscored rows retain the legacy fallback (cold
                # bounded index / partially indexed collection).
                ranked_ids = {row.id for row in semantic.rows}
                rows = list(semantic.rows) + [row for row in rows
                    if row.id not in ranked_ids and row.id not in semantic.scored_ids]
        selected: list[RetrievedMemory] = []
        # Filas de los directos seleccionados, con la versión y el sobre que
        # leyó M1: la expansión las revalida en su instantánea.
        directos: list[MemoryRow] = []
        used = 0
        for row in rows:
            sensitivity = Sensitivity(row.sensitivity)
            if sensitivity not in allowed:
                # Puerta, comprobada OTRA VEZ antes de descifrar: el SQL ya
                # filtró, pero la autorización se decide aquí, no en la
                # consulta. No se descifra ni se envía (ni con coincidencia).
                continue
            if (
                context.requested_category is not None
                and CategoryGeneral(row.category_general)
                is not context.requested_category
            ):
                continue
            try:
                envelope = self._envelope.open(
                    row.content_ciphertext,
                    expected_memory_id=row.id,
                    expected_owner=row.owner_id,
                    expected_class=MemoryClass(row.class_),
                    expected_sensitivity=sensitivity,
                )
            except MemoryEnvelopeError:
                # Fila con ligado roto (columna en claro alterada, ciphertext
                # corrupto o clave incorrecta): se OMITE, jamás se expone. No
                # se registra contenido, solo el id de la fila afectada.
                logger.warning(
                    "Recuperación: fila %s omitida por ligado roto.", row.id
                )
                continue
            cost = len(envelope.content)
            if used + cost > self._budget:
                continue
            selected.append(
                RetrievedMemory(
                    memory_id=row.id,
                    row_version=row.row_version,
                    memory_class=MemoryClass(row.class_),
                    sensitivity=sensitivity,
                    date=row.created_at.date().isoformat(),
                    provenance_kind=ProvenanceKind(envelope.provenance_kind),
                    content=envelope.content,
                )
            )
            directos.append(row)
            used += cost
            if len(selected) >= self._max:
                break
        # M2-C: sin lector, sin directos, sin cupo o sin presupuesto, ni una
        # sola consulta de expansión.
        if (
            self._links is None
            or not selected
            or len(selected) >= self._max
            or used >= self._budget
        ):
            return tuple(selected)
        invalidos, relacionados = await self._related(
            context, allowed, selected, directos, used)
        # Decisión del usuario (correctivo de M2-C): excepción a la conservación de
        # M1. Un directo que la instantánea vio olvidado, corregido o fuera de
        # la puerta se RETIRA, con todo relacionado que dependa de él. No se
        # sustituye por su versión nueva (se omite en este turno) y los demás
        # conservan su orden. La retirada solo resta: no libera cupo ni
        # presupuesto para nada más en este turno.
        return tuple(m for m in selected if m.memory_id not in invalidos) + relacionados

    # --- M2-C · un salto -------------------------------------------------------

    def _candidato(
        self, owner_id: str, directo: MemoryRow, enlace: DiscoveredLink
    ) -> _Candidato | None:
        """Condiciones de SEGUIMIENTO sobre la carga, autenticada con la misma
        interpretación que el servicio de enlaces (id, propietario, par
        indexado recalculado desde los ids autenticados)."""
        assert self._verifier is not None  # noqa: S101 - solo con lector
        try:
            carga = self._verifier.open(
                owner_id, link_id=enlace.id, endpoint_low=enlace.endpoint_low,
                endpoint_high=enlace.endpoint_high,
                payload_ciphertext=enlace.payload_ciphertext)
        except LinkIntegrityError:
            # Integridad: solo el id del enlace, como el listado de M2-B1.
            # Nunca ids de recuerdos ni el par (serían la estructura en claro).
            logger.warning("Recuperación: enlace %s omitido por carga discordante.", enlace.id)
            return None
        if carga.link_kind is not LinkKind.RELACIONADO_CON or carga.reconfirms is not None:
            return None
        if directo.id == carga.a_id:
            sellada, otro = carga.a_version, carga.b_id
        elif directo.id == carga.b_id:
            sellada, otro = carga.b_version, carga.a_id
        else:
            return None  # el directo no es un extremo real del enlace
        # Filtro previo, sin consultas: la versión sellada del directo debe ser
        # la que leyó M1. La vigencia de verdad se decide en la instantánea.
        if otro == directo.id or sellada != directo.row_version:
            return None
        return _Candidato(directo, enlace, carga, otro)

    def _cabe_un_relacionado(self, seleccionados: list[RetrievedMemory], direct_id: str) -> bool:
        """¿Cabe en el bloque, tras los directos, el relacionado MÁS barato
        posible? Se pregunta al propio ensamblador (`select_memory_block`, con
        el mismo presupuesto) con una sonda que es una cota inferior de
        cualquier relacionado real: clase y etiqueta de origen más cortas,
        un carácter de contenido. No se descifra nada."""
        ids = {m.memory_id for m in seleccionados}
        sonda_id = next(c * 32 for c in "0123456789abcdef" if c * 32 not in ids)
        sonda = RelatedMemory(
            memory_id=sonda_id, memory_class=_CLASE_MAS_CORTA,
            sensitivity=Sensitivity.EVERYDAY, date="0000-00-00",
            provenance_kind=ProvenanceKind.CORRECTION, content="x",
            via=RelatedVia(kind=LinkKind.RELACIONADO_CON, direct_id=direct_id))
        return sonda_id in select_memory_block([*seleccionados, sonda], self._budget).related_ids

    async def _related(
        self,
        context: MemoryAccessContext,
        allowed: tuple[Sensitivity, ...],
        seleccionados: list[RetrievedMemory],
        directos: list[MemoryRow],
        used: int,
    ) -> tuple[frozenset[str], tuple[RelatedMemory, ...]]:
        """Relacionados de UN salto desde los directos seleccionados, nunca
        desde otros relacionados. Orden: posición del directo, recencia del
        enlace e id del enlace (el orden del SQL). Un directo nunca vuelve a
        entrar; el alcanzado desde varios directos entra una vez, con el
        primero que resulte VÁLIDO. Mismo cupo y mismo presupuesto que los
        directos: el de contenido de M1 y, además, el del bloque que compone
        el ensamblador (metadatos, `via` y delimitadores incluidos)."""
        assert self._links is not None and self._verifier is not None  # noqa: S101
        owner = context.owner_id
        puerta = tuple(s for s in allowed if s in RELATED_SENSITIVITIES)
        # Solo expanden directos cotidianos o personales que el ensamblador
        # incluiría con este presupuesto: un relacionado de un directo que no
        # entra sería un `via` huérfano y se descartaría de todos modos.
        en_bloque = set(select_memory_block(seleccionados, self._budget).included_ids)
        expanden = [
            fila for fila in directos
            if Sensitivity(fila.sensitivity) in RELATED_SENSITIVITIES
            and _ID_INTERNO.fullmatch(fila.id)
            and fila.id in en_bloque
        ]
        if not puerta or not expanden or not self._cabe_un_relacionado(seleccionados, expanden[0].id):
            return frozenset(), ()
        descubiertos = await self._links.discover(
            owner, [self._verifier.endpoint_digest(owner, fila.id) for fila in expanden],
            limit=RELATED_LINKS_PER_DIRECT)
        candidatos = [
            candidato
            for fila, enlaces in zip(expanden, descubiertos, strict=True)
            for enlace in enlaces
            if (candidato := self._candidato(owner, fila, enlace)) is not None
        ]
        categoria = context.requested_category
        # La instantánea corre SIEMPRE que corrió el descubrimiento, aunque no
        # haya candidatos: es la lectura posterior que revalida TODOS los
        # directos seleccionados con la puerta del turno y la categoría.
        instantanea = await self._links.snapshot(
            owner,
            directs=[
                SnapshotDirect(fila.id, fila.row_version, fila.content_ciphertext)
                for fila in directos
            ],
            candidates=[
                SnapshotCandidate(
                    direct_id=c.directo.id, link_id=c.enlace.id,
                    link_version=c.enlace.row_version,
                    payload_ciphertext=c.enlace.payload_ciphertext,  # type: ignore[arg-type]
                    endpoint_low=c.enlace.endpoint_low,  # type: ignore[arg-type]
                    endpoint_high=c.enlace.endpoint_high,  # type: ignore[arg-type]
                    other_id=c.otro_id)
                for c in candidatos
            ],
            direct_sensitivities=tuple(s.value for s in allowed),
            sensitivities=tuple(s.value for s in puerta),
            category_general=None if categoria is None else categoria.value,
        )
        vistos = {fila.id for fila in directos}
        seleccion: list[RelatedMemory] = []
        for c in candidatos:
            if len(directos) + len(seleccion) >= self._max:
                break
            if c.otro_id in vistos:
                continue
            fila = instantanea.related.get(c.otro_id)
            # Todo desde la MISMA instantánea: el enlace sigue siendo la fila
            # autenticada y la regla de vigencia ÚNICA (la del listado de
            # M2-B1) se aplica a los dos extremos tal como están en ella: el
            # directo intacto respecto de M1 y el otro activo. Si no, se omite
            # en silencio: no se revela contenido ni existencia.
            estado_directo = (
                ("active", c.directo.row_version)
                if c.directo.id in instantanea.directs_intact else None
            )
            estado_otro = None if fila is None else (fila.status, fila.row_version)
            directo_es_a = c.carga.a_id == c.directo.id
            if c.enlace.id not in instantanea.links_intact or motivo_de_vigencia(
                c.carga,
                estado_directo if directo_es_a else estado_otro,
                estado_otro if directo_es_a else estado_directo,
            ) is not None:
                continue
            assert fila is not None  # noqa: S101 - vigente implica fila leída
            sensitivity = Sensitivity(fila.sensitivity)
            # Puerta del turno y categoría, comprobadas OTRA VEZ antes de
            # descifrar (el SQL ya filtró; la autorización se decide aquí).
            if sensitivity not in puerta or (
                categoria is not None
                and CategoryGeneral(fila.category_general) is not categoria
            ):
                continue
            try:
                envelope = self._envelope.open(
                    fila.content_ciphertext,
                    expected_memory_id=fila.id,
                    expected_owner=fila.owner_id,
                    expected_class=MemoryClass(fila.class_),
                    expected_sensitivity=sensitivity,
                )
            except MemoryEnvelopeError:
                # Sin ids: sería registrar en claro qué recuerdo está enlazado.
                logger.warning("Recuperación: un relacionado omitido por ligado roto.")
                continue
            cost = len(envelope.content)
            if used + cost > self._budget:
                continue
            nuevo = RelatedMemory(
                memory_id=fila.id,
                # M2-E: la revisión de la MISMA fila de la instantánea que
                # abrió el sobre, sin otra lectura. Heredar el campo no lo
                # rellena: sin esto quedaba `None` y el relacionado no entraba
                # en la lista blanca del turno.
                row_version=fila.row_version,
                memory_class=MemoryClass(fila.class_),
                sensitivity=sensitivity,
                # Fecha y procedencia del RECUERDO relacionado; la del enlace
                # es otra cosa y no se presenta.
                date=fila.created_at.date().isoformat(),
                provenance_kind=ProvenanceKind(envelope.provenance_kind),
                content=envelope.content,
                via=RelatedVia(kind=LinkKind.RELACIONADO_CON, direct_id=c.directo.id),
            )
            # Coste REAL en el bloque (cabecera, `via`, delimitadores): si el
            # ensamblador no lo incluiría detrás de lo ya elegido, no se toma.
            # Añadirlo al final no puede desplazar a nada anterior.
            prueba = select_memory_block([*seleccionados, *seleccion, nuevo], self._budget)
            if nuevo.memory_id not in prueba.related_ids:
                continue
            seleccion.append(nuevo)
            vistos.add(c.otro_id)
            used += cost
        invalidos = frozenset(fila.id for fila in directos) - instantanea.directs_intact
        return invalidos, tuple(seleccion)
