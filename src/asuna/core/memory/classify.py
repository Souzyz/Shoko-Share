"""Clasificación determinista de categoría y sensibilidad (memoria funcional).

Tablas de señales controladas (como los patrones del ScopeGuard): son las
listas de detección de ASUNA, no contenido personal almacenado, así que
viven en claro. La clasificación decide `category_general` (lista cerrada)
y de ahí la sensibilidad. Las categorías sensibles (salud, finanzas,
relaciones, ubicación) se revisan PRIMERO; si ninguna aplica, se cae al
valor por clase (persona → personas; resto → cotidiano/otros).

El matching se hace sobre una forma PLEGADA (sin acentos, minúsculas): así
"VIH", "presión arterial" o "médico" se detectan igual que sus variantes sin
acento. La forma canónica para HMAC (dedup/búsqueda) sí conserva acentos; el
plegado de aquí es SOLO para detectar señales.

Consecuencia buscada:
- Casos explícitos de salud, diagnóstico, finanzas, intimidad o ubicación
  precisa nunca se clasifican como everyday (las credenciales se rechazan
  antes de clasificar, en MemoryService).
- El LLM solo puede sugerir formas COTIDIANAS reconocidas por una allowlist
  positiva (`classify_suggestion`); cualquier caso ambiguo o sensible se
  descarta, sin confiar en una sola lista negra.
"""

from __future__ import annotations

import re
import unicodedata

from asuna.core.memory.models import (
    CategoryGeneral,
    MemoryClass,
    Sensitivity,
)


def _fold(text: str) -> str:
    """Minúsculas sin acentos ni signos combinantes (ñ → n, á → a), espacios
    colapsados. Solo para detectar señales; nunca se almacena."""
    nfkd = unicodedata.normalize("NFKD", text)
    no_marks = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return " ".join(no_marks.casefold().split())


# Construcción de patrones a partir de palabras exactas (con frontera de
# palabra a ambos lados), frases exactas (multi-palabra) y prefijos (que
# consumen el resto de la palabra con \w*). Los patrones se escriben en forma
# PLEGADA (sin acentos; ñ como n). Un prefijo como "seropositiv" así casa
# "seropositivo/a"; una palabra como "vih" solo casa la palabra completa.
def _signal(
    words: tuple[str, ...] = (),
    phrases: tuple[str, ...] = (),
    stems: tuple[str, ...] = (),
) -> re.Pattern[str]:
    parts: list[str] = []
    exact = tuple(words) + tuple(phrases)
    if exact:
        parts.append(r"\b(?:" + "|".join(exact) + r")\b")
    if stems:
        parts.append(r"\b(?:" + "|".join(stems) + r")\w*")
    return re.compile("|".join(parts))


# (category, patrón sobre texto PLEGADO). Orden = prioridad.
_CATEGORY_SIGNALS: tuple[tuple[CategoryGeneral, re.Pattern[str]], ...] = (
    (
        CategoryGeneral.SALUD,
        _signal(
            words=(
                "salud", "doctor", "doctora", "medico", "medica", "medicos",
                "hospital", "clinica", "tiroides", "presion", "diabetes",
                "colesterol", "cancer", "tumor", "terapia", "medicamento",
                "medicina", "pastilla", "pastillas", "ansiedad", "bipolar",
                "panico", "sintoma", "sintomas", "analisis", "vih", "hiv",
                "sida", "hepatitis", "covid", "epilepsia", "asma", "migrana",
                "insomnio", "biopsia",
            ),
            phrases=(
                "estudios medicos", "cita medica", "consulta medica",
                "dolor cronico", "receta medica", "me operaron",
                "me diagnosticaron", "estoy en terapia",
                "estoy en tratamiento",
            ),
            stems=(
                "enferm", "diagnostic", "diabetic", "hipertens", "quimio",
                "radioterap", "psicolog", "psiquiatr", "antidepresiv",
                "depresi", "esquizo", "trastorn", "cronic", "seropositiv",
                "embaraz", "adict", "adiccion", "alcoholism", "rehabilitac",
                "recaid", "discapacid", "cirugi", "quirurgic", "celiac",
                "alergi", "tratamiento",
            ),
        ),
    ),
    (
        CategoryGeneral.FINANZAS,
        _signal(
            words=(
                "ahorro", "ahorros", "deuda", "deudas", "banco", "credito",
                "prestamo", "prestamos", "sueldo", "salario", "nomina",
                "inversion", "inversiones", "hipoteca", "quiebra", "moroso",
                "cobranza", "clabe", "criptomoneda", "bitcoin",
            ),
            phrases=(
                "tarjeta de credito", "tarjeta de debito", "cuenta bancaria",
                "mis finanzas", "mi dinero", "mis ingresos", "mis gastos",
                "mi presupuesto", "numero de cuenta", "mi patrimonio",
            ),
        ),
    ),
    (
        CategoryGeneral.RELACIONES,
        _signal(
            words=(
                "novia", "novio", "pareja", "esposa", "esposo", "amante",
                "matrimonio", "divorcio", "ruptura", "infidelidad", "celos",
                "abuso", "intimidad",
            ),
            phrases=(
                "mi ex", "pelea con", "conflicto con", "me pelee con",
                "relacion sentimental", "nos separamos", "me engano",
                "terminamos",
            ),
            stems=("enamorad",),
        ),
    ),
    (
        CategoryGeneral.UBICACION,
        _signal(
            phrases=(
                "vivo en", "mi direccion", "mi domicilio", "donde vivo",
                "mi casa esta en", "mis coordenadas", "mi ubicacion",
                "mi calle", "codigo postal", "mi colonia", "numero exterior",
                "numero interior", "trabajo queda en",
            ),
        ),
    ),
    # The same sensitivity gate applies to English personal statements.
    (CategoryGeneral.SALUD, _signal(
        words=("health", "therapy", "therapist", "anxiety", "depression",
               "medication", "medicine", "illness", "disease", "surgery",
               "pain", "pregnancy", "pregnant", "addiction", "disability"),
        stems=("diagnos", "allerg", "psychiatr", "chemotherap"),
    )),
    (CategoryGeneral.FINANZAS, _signal(
        words=("bank", "loan", "debt", "mortgage", "salary", "income",
               "savings", "investment", "credit", "debit", "budget"),
        phrases=("account number", "my money", "my finances"),
    )),
    (CategoryGeneral.RELACIONES, _signal(
        words=("girlfriend", "boyfriend", "wife", "husband", "spouse",
               "divorce", "affair", "intimacy", "abuse", "marriage"),
    )),
    (CategoryGeneral.UBICACION, _signal(
        phrases=("i live in", "my address", "my location", "my coordinates",
                 "my street", "my home is", "postal code", "zip code"),
    )),
)

_SENSITIVITY_BY_CATEGORY = {
    CategoryGeneral.SALUD: Sensitivity.HIGHLY_SENSITIVE,
    CategoryGeneral.FINANZAS: Sensitivity.HIGHLY_SENSITIVE,
    CategoryGeneral.RELACIONES: Sensitivity.HIGHLY_SENSITIVE,
    CategoryGeneral.UBICACION: Sensitivity.PRIVATE,
    CategoryGeneral.PERSONAS: Sensitivity.PERSONAL,
    CategoryGeneral.COTIDIANO: Sensitivity.EVERYDAY,
    CategoryGeneral.OTROS: Sensitivity.PERSONAL,
}

# Allowlist POSITIVA de formas cotidianas para SUGERENCIAS del LLM. No basta
# con que no haya señal sensible: la sugerencia debe encajar en una forma
# claramente cotidiana (gusto, rutina, persona cercana no íntima, dato
# práctico). Cualquier caso ambiguo se descarta. Patrones en forma plegada.
_EVERYDAY_ALLOWLIST = re.compile(
    r"\b("
    r"(me|le|les|te|nos) (gusta|gustan|encanta|encantan|fascina|fascinan|"
    r"choca|chocan)"
    r"|prefier[oae]|disfrut[oa]|favorit[oa]|es fan de|soy fan de|"
    r"aficionad[oa]"
    r"|suel[oe]|acostumbr[oa]|todos los (dias|lunes|martes|miercoles|jueves|"
    r"viernes|sabados|domingos)|cada (dia|manana|tarde|noche|semana|"
    r"fin de semana)|normalmente|por lo general|de costumbre|de rutina"
    r"|es (mi|su|un|una) (amig[oa]|herman[oa]|prim[oa]|vecin[oa]|"
    r"companer[oa]|colega|conocid[oa]|jef[ae]|maestr[oa]|profesor[a]?)"
    r"|trabaja (en|de|como|para)|estudia (en|para|la|una)"
    r"|mi talla|numero de zapato|su cumpleanos|mi cumpleanos"
    r"|mi (?:amig[oa]|herman[oa]|prim[oa]|colega|vecin[oa]) se llama"
    r"|es vegetarian[oa]|es vegan[oa]|toma (cafe|te|agua)"
    r"|i (?:(?:do not|don't) )?(like|love|prefer|enjoy|usually|normally)|my (favorite|favourite|birthday)"
    r"|my (?:sister|brother|friend|cousin|colleague)(?:'s name is| is called)"
    r"|is my (?:sister|brother|friend|cousin|colleague)"
    r")\b"
)

# A deliberately narrow source grammar, separate from content classification.
# Abstention means insufficient evidence for an automatic suggestion, not that
# the statement is false. Explicit SAVE/confirmation never uses this grammar.
_SOURCE_START = re.compile(
    r"(?:(?:no )?me (?:gusta|gustan|encanta|encantan|fascina|fascinan|choca|chocan)"
    r"|prefiero|disfruto|soy fan de|suelo|acostumbro|normalmente|por lo general"
    r"|mi (?:talla|cumpleanos)|[a-z]+ es mi (?:amig[oa]|herman[oa]|prim[oa]|"
    r"vecin[oa]|companer[oa]|colega|jef[ae]|maestr[oa]|profesor[a]?)"
    r"|mi (?:amig[oa]|herman[oa]|prim[oa]|colega|vecin[oa]) se llama"
    r"|my (?:sister|brother|friend|cousin|colleague)(?:'s name is| is called)"
    r"|[a-z]+ is my (?:sister|brother|friend|cousin|colleague)"
    r"|i (?:(?:do not|don't) )?(?:like|love|prefer|enjoy|usually|normally)|my (?:favorite|favourite|birthday))\b"
)
_NON_ASSERTIVE_SOURCE = re.compile(
    r"\b(?:if|would|could|might|should|imagine|pretend|suppose|roleplay|"
    r"hypothetical\w*|fictional|si|podria\w*|deberia\w*|quisiera|ojala|"
    r"imagina\w*|supong\w*|fingi\w*|hipotetic\w*|fictici\w*)\b"
    r"|\b(?:in (?:this|a|the) (?:story|novel|scene)|"
    r"en (?:esta|una|la) (?:historia|novela|escena))\b"
)


def suggestion_source(text: str) -> str | None:
    """Return one direct everyday assertion suitable for a literal proposal.

    Greetings and final punctuation can be omitted. Questions, quotation,
    conditional/fictional frames and compound sentences require explicit SAVE
    instead. This is a bounded input contract, not semantic truth detection.
    """
    if not text or len(text) > 500 or re.search(r'[?¿\n\r;"“”«»]', text):
        return None
    source = re.sub(r"^(?:hola|hey|hi)[,!\s]+", "", text.strip(), flags=re.I)
    source = source.rstrip(".! ")
    folded = _fold(source)
    if "." in source or not _SOURCE_START.match(folded):
        return None
    if _NON_ASSERTIVE_SOURCE.search(folded):
        return None
    if classify_suggestion(source, MemoryClass.PRACTICAL_FACT) is None:
        return None
    return source


def suggestion_matches_source(content: str, source_text: str) -> bool:
    """No model additions, dropped negations, changed subject or paraphrases."""
    source = suggestion_source(source_text)
    if source is None:
        return False
    def canonical(value: str) -> str:
        return " ".join(unicodedata.normalize("NFC", value).casefold().split()).rstrip(".!")
    return canonical(content) == canonical(source)


def classify_category(content: str, memory_class: MemoryClass) -> CategoryGeneral:
    folded = _fold(content)
    for category, pattern in _CATEGORY_SIGNALS:
        if pattern.search(folded):
            return category
    if memory_class is MemoryClass.PERSON:
        return CategoryGeneral.PERSONAS
    if memory_class in (
        MemoryClass.PREFERENCE,
        MemoryClass.ROUTINE,
        MemoryClass.PRACTICAL_FACT,
    ):
        return CategoryGeneral.COTIDIANO
    return CategoryGeneral.OTROS


def sensitivity_for(category: CategoryGeneral) -> Sensitivity:
    return _SENSITIVITY_BY_CATEGORY[category]


def classify(content: str, memory_class: MemoryClass) -> tuple[CategoryGeneral, Sensitivity]:
    category = classify_category(content, memory_class)
    return category, sensitivity_for(category)


def classify_suggestion(
    content: str, memory_class: MemoryClass
) -> tuple[CategoryGeneral, Sensitivity] | None:
    """Clasificación conservadora para sugerencias del LLM.

    Devuelve (categoría, sensibilidad) SOLO si el contenido:
      1. no dispara ninguna señal sensible (queda everyday/personal), Y
      2. encaja POSITIVAMENTE en la allowlist de formas cotidianas.
    En cualquier otro caso devuelve None (se descarta). Así una sugerencia
    ambigua o sensible nunca se guarda, sin depender de una sola lista negra.
    """
    category, sensitivity = classify(content, memory_class)
    if sensitivity not in (Sensitivity.EVERYDAY, Sensitivity.PERSONAL):
        return None
    if not _EVERYDAY_ALLOWLIST.search(_fold(content)):
        return None
    return category, sensitivity
