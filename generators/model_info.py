"""Infos modèle pour les pieds de page : tarif, cache, mention de confidentialité."""
from analyzers.llm_enricher import PRICING  # source unique des tarifs

UNKNOWN_PRICING_NOTE = "modèle sans tarif connu : vérifier que le traitement reste interne"


def pricing_for(model: str):
    """Dict {'input','output'} ou None si le modèle n'a pas de tarif connu."""
    return PRICING.get(model)


def model_line(model: str, cache_active: bool) -> str:
    p = pricing_for(model)
    cache = "oui" if cache_active else "non"
    if p:
        return f"Modèle : {model} | Input ${p['input']:.2f}/1M · Output ${p['output']:.2f}/1M | Cache actif : {cache}"
    return f"Modèle : {model} | {UNKNOWN_PRICING_NOTE} | Tarification : n/a | Cache actif : {cache}"


def privacy_line(model: str | None, no_llm: bool = False) -> str:
    """Décrit le niveau d'externalisation des données dans le rapport."""
    if no_llm:
        return "Analyse déterministe - zéro donnée transmise à un LLM"
    if model and pricing_for(model):
        return "Traitement LLM externe - confidentialité des données à contrôler"
    return f"{UNKNOWN_PRICING_NOTE[0].upper()}{UNKNOWN_PRICING_NOTE[1:]}"
