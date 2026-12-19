"""Infos modèle pour les pieds de page : tarif, cache, mention de confidentialité."""
from analyzers.llm_enricher import PRICING  # source unique des tarifs


def pricing_for(model: str):
    """Dict {'input','output'} ou None si le modèle n'a pas de tarif (LLM interne)."""
    return PRICING.get(model)


def model_line(model: str, cache_active: bool) -> str:
    p = pricing_for(model)
    cache = "oui" if cache_active else "non"
    if p:
        return f"Modèle : {model} | Input ${p['input']:.2f}/1M · Output ${p['output']:.2f}/1M | Cache actif : {cache}"
    return f"Modèle : {model} | LLM interne Orange | Tarification : n/a | Cache actif : {cache}"


def __post_init__(self) -> None:
    if not self.no_llm:
        from config import settings
        settings.validate_for_llm()
        try:
            import llm_client
        except ImportError as exc:
            raise RuntimeError(
                "Enrichissement LLM indisponible (llm_client absent). Utiliser --no-llm."
            ) from exc
        self.model = llm_client.effective_model(self.model)