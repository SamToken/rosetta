"""
KB Context Provider — Enrichissement des prompts LLM depuis la KB existante
============================================================================
Charge les fiches KB (Markdown + frontmatter YAML) et retourne un bloc
de contexte métier à injecter dans LLMEnricher et BugEnricher.

Objectifs :
- Éviter les doublons (règle déjà documentée → ne pas la re-générer)
- Enrichir le prompt avec les règles déjà connues du même domaine/fichier
- Améliorer la confiance LLM par triangulation avec le KB existant

Dépendances : python-frontmatter + pyyaml (déjà requis par kb_import.py)
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


try:
    import frontmatter as _fm
    _HAS_FRONTMATTER = True
except ImportError:
    _HAS_FRONTMATTER = False


@dataclass
class KBEntry:
    """Une entrée KB chargée depuis une fiche Markdown."""
    nom: str
    kb_type: str       # regle, code, colonne, vue, requete
    domaine: str
    confiance: str     # high, medium, inferred
    label: str
    semantique: str
    fichier: str       # kb_fichier — chemin relatif au repo source
    source_path: Path
    concepts: str = ""
    migration_note: str = ""


class KBContextProvider:
    """
    Charge une KB depuis un répertoire de fiches .md et expose un contexte
    pertinent pour un fichier PHP donné.

    Usage :
        kb = KBContextProvider(Path("/path/to/kb"))
        ctx = kb.context_for("MyService.php")
        # → bloc Markdown compact à injecter dans le prompt LLM
    """

    MAX_CONTEXT_CHARS = 3_000
    #: Budget tokens COMMUN fiches + inventaire schéma (priorité : fiches d'abord).
    SCHEMA_TOTAL_TOKEN_BUDGET = 8_000

    def __init__(
        self,
        kb_root: Path,
        verbose: bool = True,
        schema_inventory: Optional[str] = None,
        schema_detail: Optional[object] = None,
    ):
        if not _HAS_FRONTMATTER:
            raise ImportError(
                "python-frontmatter requis : pip install python-frontmatter"
            )
        self.kb_root = Path(kb_root)
        self._verbose = verbose
        #: Bloc inventaire Oracle pré-calculé (couche 1), injecté à la demande par
        #: ``context_for(include_schema=True)``. Précalculé une fois par
        #: l'assembleur (audit_service) via ``KBService.export_schema_inventory``.
        self._schema_inventory = schema_inventory
        #: SchemaDetailProvider (couche 2), injecté par fichier via
        #: ``context_for(detail_for_source=…)``. None ou inactif → couche 1 seule.
        self._schema_detail = schema_detail
        self._entries: list[KBEntry] = []
        self._load()

    @staticmethod
    def _tok(text: str) -> int:
        """Estimation grossière ~4 chars/token (garde-fou budget, pas de dépendance)."""
        return max(1, len(text) // 4)

    def __len__(self) -> int:
        return len(self._entries)

    # ------------------------------------------------------------------
    # Chargement
    # ------------------------------------------------------------------

    def _load(self) -> None:
        count = 0
        for md_path in sorted(self.kb_root.rglob("*.md")):
            try:
                post = _fm.load(str(md_path))
            except Exception:
                continue
            if "kb_type" not in post.metadata:
                continue

            meta = post.metadata
            content = post.content

            # Domaine : frontmatter > nom du sous-répertoire parent
            domaine = str(
                meta.get("kb_domaine") or md_path.parent.name or ""
            )

            if str(meta.get("kb_type")) == "relation":
                from_meta = meta.get("from") or {}
                to_meta = meta.get("to") or {}
                kind = str(meta.get("kind", "implies"))
                from_val = str(from_meta.get("value", "?"))
                to_val = str(to_meta.get("value", "?"))
                entry = KBEntry(
                    nom=str(meta.get("kb_nom", md_path.stem)),
                    kb_type="relation",
                    domaine=domaine,
                    confiance=str(meta.get("kb_confiance", "medium")),
                    label=f"Relation {kind}: {from_val} → {to_val}",
                    semantique=(
                        _extract_section(content, "Sémantique")
                        or _extract_section(content, "Semantique")
                    ),
                    fichier="",  # scoring par domaine uniquement
                    source_path=md_path,
                    concepts=_extract_section(content, "Conditions"),
                )
                self._entries.append(entry)
                count += 1
                continue

            entry = KBEntry(
                nom=str(meta.get("kb_nom", md_path.stem)),
                kb_type=str(meta.get("kb_type", "regle")),
                domaine=domaine,
                confiance=str(meta.get("kb_confiance", "medium")),
                label=_extract_section(content, "Label"),
                semantique=(
                    _extract_section(content, "Sémantique")
                    or _extract_section(content, "Semantique")
                ),
                fichier=str(meta.get("kb_fichier", "")),
                source_path=md_path,
                concepts=(
                    _extract_section(content, "Concepts / Conditions / Constantes")
                    or _extract_section(content, "Concepts")
                    or _extract_section(content, "Conditions")
                ),
                migration_note=str(meta.get("kb_migration", "")),
            )
            self._entries.append(entry)
            count += 1

        if self._verbose:
            print(f"  [KB] {count} fiche(s) chargée(s) depuis {self.kb_root}")

    # ------------------------------------------------------------------
    # Requête
    # ------------------------------------------------------------------

    def context_for(
        self,
        filename: str,
        domain: Optional[str] = None,
        max_chars: int = MAX_CONTEXT_CHARS,
        include_schema: bool = False,
        detail_for_source: Optional[str] = None,
    ) -> str:
        """
        Retourne un bloc compact de règles KB pertinentes pour `filename`.

        Matching (par score décroissant) :
          +3  kb_fichier contient le stem du fichier analysé
          +2  nom de l'entrée contient le stem
          +2  domaine exact
          +1  domaine partiel (sous-chaîne)

        ``include_schema`` : ajoute l'inventaire Oracle résident (couche 1). Ne le
        passe à True QUE sur les prompts au footprint base (décidé par flag via
        ``db_relevance.method_touches_db``).

        ``detail_for_source`` : code du fichier à scanner pour la couche 2 (détail
        des tables référencées). Ignoré si aucun ``schema_detail`` actif.

        Priorité de budget EXPLICITE sous ``SCHEMA_TOTAL_TOKEN_BUDGET`` :
        fiches curées > inventaire (couche 1) > détail (couche 2). Chaque couche
        n'est ajoutée que si elle tient ENTIÈRE ; sinon elle est abandonnée en
        bloc (warning), jamais tronquée ni partielle.
        """
        stem = Path(filename).stem.lower()
        matches = self._score_and_sort(stem, domain)
        fiche_block = _format_context(matches, max_chars) if matches else ""

        if not include_schema or not self._schema_inventory:
            return fiche_block

        budget = self.SCHEMA_TOTAL_TOKEN_BUDGET
        parts = [fiche_block] if fiche_block else []
        used = self._tok(fiche_block)

        # Couche 1 — inventaire (prioritaire après les fiches).
        inv = self._schema_inventory
        if used + self._tok(inv) > budget:
            if self._verbose:
                print(
                    f"  [KB] ⚠ inventaire schéma non injecté ({filename}) : fiches "
                    f"({used} tok) + inventaire ({self._tok(inv)} tok) > budget "
                    f"{budget}. Injecté SANS inventaire (jamais partiel)."
                )
            return fiche_block
        parts.append(inv)
        used += self._tok(inv)

        # Couche 2 — détail par fichier (si actif et place restante).
        if self._schema_detail is not None and detail_for_source:
            det = self._schema_detail.detail_block_for(detail_for_source, filename)
            if det and used + self._tok(det) <= budget:
                parts.append(det)
            elif det and self._verbose:
                print(
                    f"  [KB] ⚠ détail schéma non injecté ({filename}) : "
                    f"{self._tok(det)} tok ne tient pas dans le budget restant "
                    f"{budget - used}. Couche 1 conservée."
                )

        return "\n\n".join(parts)

    def domain_entries(self, domain: str) -> list[KBEntry]:
        """Toutes les entrées d'un domaine donné."""
        d = domain.lower()
        return [e for e in self._entries if e.domaine.lower() == d]

    def bug_entries_for(
        self, filename: str, domain: Optional[str] = None
    ) -> list[KBEntry]:
        """Retourne les entrées kb_type=bug pertinentes pour `filename` (score > 0).

        Score :
          +3  kb_fichier contient le stem du fichier analysé
          +2  kb_nom contient le stem
          +2  domaine exact
          +1  domaine partiel (sous-chaîne)

        Le domaine est indispensable : un bug est souvent ancré sur un fichier
        voisin du même domaine (ex : bug documenté sur `…ExecutionController.php`
        mais remonté à l'analyse de `…Service.php`). Sans lui, ces bugs ne
        remontaient jamais. À défaut de domaine explicite, on retombe sur le
        stem — cohérent avec ``_score_and_sort``."""
        stem = Path(filename).stem.lower()
        dom = (domain or stem).lower()
        scored: list[tuple[int, KBEntry]] = []
        for e in self._entries:
            if e.kb_type != "bug":
                continue
            score = 0
            if stem and stem in e.fichier.lower():
                score += 3
            if stem and stem in e.nom.lower():
                score += 2
            ed = e.domaine.lower()
            if dom and ed:
                if ed == dom:
                    score += 2
                elif dom in ed or ed in dom:
                    score += 1
            if score > 0:
                scored.append((score, e))
        scored.sort(key=lambda x: -x[0])
        return [e for _, e in scored]

    def _score_and_sort(
        self, stem: str, domain: Optional[str]
    ) -> list[KBEntry]:
        scored: list[tuple[int, KBEntry]] = []
        for e in self._entries:
            score = 0
            if stem and stem in e.fichier.lower():
                score += 3
            if stem and stem in e.nom.lower():
                score += 2
            if domain:
                d = domain.lower()
                if e.domaine.lower() == d:
                    score += 2
                elif d in e.domaine.lower() or e.domaine.lower() in d:
                    score += 1
            if score > 0:
                scored.append((score, e))
        scored.sort(key=lambda x: -x[0])
        return [e for _, e in scored]


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _extract_section(content: str, header: str) -> str:
    """Extrait le texte brut d'une section ## Header (jusqu'à la suivante)."""
    pattern = re.compile(
        rf"^##\s+{re.escape(header)}\s*\n(.*?)(?=^##\s|\Z)",
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    m = pattern.search(content)
    if not m:
        return ""
    # Supprimer les blocs de code — trop longs pour un contexte prompt
    text = re.sub(r"```.*?```", "", m.group(1), flags=re.DOTALL).strip()
    # Normaliser les lignes vides multiples
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def _format_context(entries: list[KBEntry], max_chars: int) -> str:
    """
    Formate les entrées en bloc texte compact pour injection dans un prompt LLM.
    Tronque proprement si `max_chars` est atteint.
    """
    header = (
        "════ RÈGLES MÉTIER CONNUES (KB Rosetta) ════\n"
        "Ces règles sont déjà documentées. Évite les doublons "
        "et enrichis avec ces concepts si pertinents :\n\n"
    )
    footer = "\n════ FIN RÈGLES KB ════"

    body_lines: list[str] = []
    chars_used = len(header) + len(footer)

    for e in entries:
        parts = [
            f"[{e.kb_type.upper()} — {e.nom}]"
            f" (domaine: {e.domaine}, confiance: {e.confiance})",
            f"  Label     : {e.label}",
            f"  Sémantique: {e.semantique[:300]}",
        ]
        if e.concepts:
            # Extraire seulement les 2 premières lignes non-vides des concepts
            concept_lines = [
                l.strip()
                for l in e.concepts.splitlines()
                if l.strip() and not l.strip().startswith("|")
            ][:2]
            if concept_lines:
                parts.append("  Concepts  : " + " | ".join(concept_lines))
        if e.migration_note and e.migration_note not in ("non", "partiel", "requis", ""):
            parts.append(f"  Migration : {e.migration_note[:150]}")
        parts.append("")

        block = "\n".join(parts) + "\n"
        if chars_used + len(block) > max_chars:
            remaining = max_chars - chars_used
            if remaining > 120:
                body_lines.append(block[:remaining].rstrip() + " […]")
            break
        body_lines.append(block)
        chars_used += len(block)

    return header + "".join(body_lines) + footer
