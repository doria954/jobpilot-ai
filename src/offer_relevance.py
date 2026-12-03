"""Small, shared rules for recognizing data work beyond job-title keywords."""
from __future__ import annotations

import re
import unicodedata


def fold(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    return " ".join("".join(char for char in text if not unicodedata.combining(char)).split())


_MISSION_GROUPS = {
    "analysis": re.compile(r"\b(?:analy[sz](?:e|es|ed|ing|ation|ations|e|er|ant|se|ses|sees|ser|ses|sees)|analyse|analyses|analyser|analysant|etudier|etude|study|studies|insights?|investigat\w*)\b", re.I),
    "data": re.compile(r"\b(?:data|donnees?|datasets?|bases? de donnees|statistiques?|statistics|kpi|indicateurs?|metrics?)\b", re.I),
    "reporting": re.compile(r"\b(?:reporting|dashboards?|tableaux? de bord|visuali[sz]ation|visualiser|power\s?bi|tableau|looker|excel|power query)\b", re.I),
    "operations": re.compile(r"\b(?:etl|elt|pipelines?|traitement|exploitation|processing|quality|qualite|governance|gouvernance|cleaning|nettoyage|segmentation|forecast(?:ing)?|previsions?|automation|automatisation|automatiser|rpa)\b", re.I),
}
_ANALYTICAL_TITLE = re.compile(
    r"\b(?:analyst|analyste|analytics|insights?|reporting|performance|operations?|op[eé]rations?|"
    r"marketing|campaign|crm|people|human resources|ressources humaines|finance|financial|"
    r"supply chain|logistics|logistique|business|strategy|strat[eé]gie|product|project|"
    r"chef(?:fe)? de projet|charg[eé] d'?e?tudes|quality|qualit[eé]|scientist|engineer|"
    r"ing[eé]nieur|consultant)\b",
    re.I,
)
_TARGET_TITLE = re.compile(
    r"\b(?:data|big data|analytics|business intelligence|machine learning|mlops|"
    r"artificial intelligence|intelligence artificielle|\bia\b|\bai\b|data quality|"
    r"data governance|automation|automatisation|neural|statistic\w*)\b",
    re.I,
)

_COMPATIBLE_STUDY = re.compile(
    r"\b(?:data|big data|informatique|computer science|computer engineering|"
    r"mathematics?|math[eé]matiques?|applied math|math[eé]matiques appliqu[eé]es|"
    r"statistics?|statistiques?|quantitative|scientific|scientifique|engineering|"
    r"ing[eé]nierie|business intelligence|intelligence artificielle|artificial intelligence|"
    r"machine learning|sciences? des donn[eé]es)\b",
    re.I,
)
_SPECIFIC_STUDY_REQUIREMENT = re.compile(
    r"\b(?:degree|diploma|bachelor|master|major|stud(?:y|ying|ent)|formation|"
    r"dipl[oô]me|licence|master|[eé]tudes|[eé]tudiant\w*|sp[eé]cialisation)\b"
    r".{0,70}\b(?:marketing|psychology|psychologie|law|droit|human resources|"
    r"ressources humaines|accounting|comptabilit[eé])\b|"
    r"\b(?:marketing|psychology|psychologie|law|droit|human resources|"
    r"ressources humaines|accounting|comptabilit[eé])\b.{0,70}"
    r"\b(?:degree|diploma|bachelor|master|major|stud(?:y|ying|ent)|formation|"
    r"dipl[oô]me|licence|master|[eé]tudes|[eé]tudiant\w*|sp[eé]cialisation)\b",
    re.I,
)


def mission_groups(description: object) -> set[str]:
    text = fold(description)
    return {name for name, pattern in _MISSION_GROUPS.items() if pattern.search(text)}


def is_data_relevant_role(title: object, description: object = "") -> bool:
    """Require meaningful data work, not a stray mention of the word Data."""
    title_text = fold(title)
    groups = mission_groups(description)
    if _TARGET_TITLE.search(title_text):
        if re.search(r"\b(?:business developer|business development|sales|commercial|account executive)\b", title_text):
            return len(groups) >= 3 and bool({"analysis", "reporting", "operations"} & groups)
        return True
    return bool(_ANALYTICAL_TITLE.search(title_text) and len(groups) >= 2
                and bool({"analysis", "reporting", "operations"} & groups))


def education_requirement(description: object, education_level: object = "") -> str:
    """Return compatible, incompatible, or unknown from explicit study requirements."""
    description_text = fold(description)
    headings = re.compile(
        r"\b(?:profil recherch[eé]|votre profil|formation|qualifications?|requirements?|"
        r"what you(?:'|’)ll bring|what we(?:'|’)re looking for|your profile|education)\b",
        re.I,
    )
    match = headings.search(description_text)
    profile_text = ""
    if match:
        profile_text = description_text[match.end():]
        next_heading = re.search(
            r"\b(?:missions?|responsabilit[eé]s?|your mission|what you(?:'|’)ll do|"
            r"responsibilities|about us|[aà] propos|avantages|benefits)\b",
            profile_text, re.I,
        )
        if next_heading:
            profile_text = profile_text[:next_heading.start()]
        profile_text = profile_text[:2500]
    requirement_text = " ".join((profile_text, fold(education_level)))
    if not requirement_text.strip():
        return "unknown"
    text = requirement_text
    m2_only = re.search(
        r"\b(?:master\s*2|m2|second[- ]year master|2nd[- ]year master)\b.{0,55}"
        r"\b(?:only|exclusively|exclusivement|uniquement|reserved|r[eé]serv[eé])\b|"
        r"\b(?:only|exclusively|exclusivement|uniquement|reserved|r[eé]serv[eé])\b.{0,55}"
        r"\b(?:master\s*2|m2|second[- ]year master|2nd[- ]year master)\b", text, re.I,
    )
    if m2_only:
        return "incompatible"
    if _COMPATIBLE_STUDY.search(text):
        return "compatible"
    if _SPECIFIC_STUDY_REQUIREMENT.search(text):
        return "incompatible"
    return "unknown"
