"""Shared, conservative geography rules for JobPilot offer discovery."""
from __future__ import annotations

import re
import unicodedata


METROPOLITAN_DEPARTMENTS = frozenset(
    [f"{number:02d}" for number in range(1, 96) if number != 20] + ["2A", "2B", "20"]
)
DROM_COM_CODES = frozenset({"971", "972", "973", "974", "975", "976", "977", "978", "984", "986", "987", "988", "989"})


def _fold(value: object) -> str:
    raw = unicodedata.normalize("NFKD", str(value or "").casefold())
    return " ".join("".join(char for char in raw if not unicodedata.combining(char)).split())


_DROM_COM = (
    "guadeloupe", "martinique", "guyane", "french guiana", "reunion", "la reunion", "mayotte",
    "saint-pierre-et-miquelon", "saint pierre and miquelon", "saint-barthelemy", "saint barthelemy",
    "saint-martin", "saint martin", "wallis-et-futuna", "wallis and futuna", "polynesie francaise",
    "french polynesia", "nouvelle-caledonie", "new caledonia", "terres australes", "clipperton",
    "drom", "com", "dom-tom",
)
_FOREIGN = (
    "united states", "usa", "us remote", "remote us", "new york", "washington, d.c.", "canada", "toronto", "montreal", "montréal", "united kingdom", "london", "england", "scotland", "wales", "ireland",
    "spain", "espagne", "germany", "allemagne", "switzerland", "suisse", "belgium", "belgique",
    "italy", "italie", "portugal", "netherlands", "pays-bas", "luxembourg", "poland", "pologne",
    "bulgaria", "sofia", "australia", "japan", "india", "china", "singapore", "malaysia", "thailand",
    "vietnam", "morocco", "maroc", "tunisia", "algeria", "senegal", "cote d'ivoire", "ivory coast",
    "brazil", "mexico", "argentina", "colombia", "panama", "israel", "united arab emirates", "uae",
    "sweden", "norway", "denmark", "finland", "austria", "czech republic", "romania", "greece",
    "ukraine", "russia", "new zealand", "hong kong", "south korea", "taiwan", "south africa", "monaco",
    "bogota", "bogotá", "milan", "dakar", "lausanne", "zurich", "zürich", "shanghai", "sydney", "tokyo",
    # Frequent cities must be recognized even when an alert omits the country.
    "amsterdam", "rotterdam", "utrecht", "the hague", "den haag", "berlin", "munich", "münchen",
    "hamburg", "frankfurt", "barcelona", "madrid", "valencia", "lisbon", "lisbonne", "brussels",
    "bruxelles", "geneva", "genève", "basel", "bern", "dublin", "edinburgh", "manchester",
    "copenhagen", "stockholm", "oslo", "helsinki", "prague", "vienna", "wien", "rome", "roma",
)
_METROPOLITAN_REGIONS = (
    "auvergne-rhone-alpes", "bourgogne-franche-comte", "bretagne", "centre-val de loire", "corse",
    "grand est", "hauts-de-france", "normandie", "nouvelle-aquitaine", "occitanie", "pays de la loire",
    "provence-alpes-cote d'azur", "ile-de-france",
)
_METROPOLITAN_CITY_HINTS = (
    "lille", "lyon", "marseille", "toulouse", "nantes", "strasbourg", "nice", "rennes", "montpellier",
    "bordeaux", "rouen", "caen", "dijon", "besancon", "orleans", "tours", "reims", "metz", "nancy",
    "limoges", "poitiers", "clermont-ferrand", "grenoble", "saint-etienne", "aix-en-provence", "avignon",
    "perpignan", "pau", "bayonne", "amiens", "calais", "ajaccio", "bastia", "versailles", "paris",
    "la defense", "courbevoie", "puteaux", "nanterre", "saint denis", "saint-denis",
    "boulogne billancourt", "boulogne-billancourt", "issy les moulineaux", "issy-les-moulineaux",
    "levallois", "neuilly sur seine", "neuilly-sur-seine", "montreuil", "clichy", "suresnes",
    "vincennes", "creteil", "massy", "saclay",
)
_GIRONDE_CITIES = (
    "bordeaux", "talence", "pessac", "merignac", "begles", "cenon", "lormont", "gradignan", "bruges",
    "blanquefort", "le haillan", "saint medard en jalles", "parempuyre", "cestas", "libourne", "arcachon",
    "la teste de buch",
)


def department_code(location: object = "", department: object = "") -> str | None:
    raw = _fold(department).upper().replace(" ", "")
    if raw in METROPOLITAN_DEPARTMENTS or raw in DROM_COM_CODES:
        return raw
    text = str(location or "").upper()
    postal = re.search(r"\b(\d{5})\b", text)
    if postal:
        prefix = postal.group(1)[:2]
        if prefix == "20":
            return prefix
        if prefix in METROPOLITAN_DEPARTMENTS or prefix in {code[:2] for code in DROM_COM_CODES}:
            return prefix
    code = re.search(r"(?<!\d)(2A|2B|\d{2,3})(?!\d)", text)
    if code:
        candidate = code.group(1)
        if candidate in METROPOLITAN_DEPARTMENTS or candidate in DROM_COM_CODES:
            return candidate
    return None


def location_scope(location: object = "", *, department: object = "", region: object = "") -> str:
    """Return ``metropole``, ``outside`` only on evidence, or ``unknown``."""
    text = _fold(" ".join(str(value or "") for value in (location, department, region)))
    code = department_code(location, department)
    if (code in DROM_COM_CODES or any(re.search(rf"\b{re.escape(marker)}\b", text) for marker in _DROM_COM)
            or re.search(r"\b(?:97[1-8]|98[4-9])\b", text)):
        return "outside"
    if any(re.search(rf"\b{re.escape(marker)}\b", text) for marker in _FOREIGN):
        return "outside"
    if re.search(r"(?:^|[\s,])us(?:$|[\s,])", text):
        return "outside"
    if code in METROPOLITAN_DEPARTMENTS:
        return "metropole"
    if any(region in text for region in _METROPOLITAN_REGIONS):
        return "metropole"
    if "france" in text or "francais" in text or "française" in text or "france metropolitaine" in text:
        return "metropole"
    if any(re.search(rf"\b{re.escape(city)}\b", text) for city in _METROPOLITAN_CITY_HINTS):
        return "metropole"
    return "unknown"


def is_gironde(location: object = "", *, department: object = "") -> bool:
    text = _fold(" ".join((str(location or ""), str(department or ""))))
    code = department_code(location, department)
    if code == "33" or "gironde" in text or re.search(r"\b33\d{3}\b", text):
        return True
    return any(re.search(rf"\b{re.escape(city)}\b", text) for city in _GIRONDE_CITIES)
