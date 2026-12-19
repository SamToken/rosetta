"""
Business Aggregator — Synthèse transverse de plusieurs IRSchema
===============================================================
Collecte les IRSchema de l'ensemble du périmètre analysé et en
extrait la logique transverse selon trois axes :
  1. Logiques dupliquées entre contrôleurs
  2. Glossaire unifié des champs de données
  3. Dépendances tierces communes

Produit un AggregatedInsights utilisé par GlobalAuditGenerator.
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from ir.schema import IRSchema, Flag, ImpactCategory, LLMInsight
from analyzers.llm_enricher import TokenUsage

_GLOSSARY_GENERIC = frozenset({
    'data', 'result', 'this', 'value', 'type', 'key', 'label', 'val', 'id',
    'name', 'error', 'return', 'action', 'status', 'objet', 'objets', 'ok',
    'true', 'false', 'null', 'class', 'message', 'count', 'item', 'obj',
    'date', 'time', 'code', 'info', 'user', 'text', 'url', 'list', 'tab',
})


# =============================================================================
# Structures de données agrégées
# =============================================================================

@dataclass
class DuplicateRule:
    """Règle métier identique détectée dans plusieurs contrôleurs."""
    rule_key: str           # clé normalisée (premiers 60 chars)
    example_rule: str       # texte complet de l'exemple
    controllers: list[str]  # noms des contrôleurs concernés
    count: int


@dataclass
class GlossaryEntry:
    """Terme du glossaire présent dans un ou plusieurs contrôleurs."""
    field_name: str         # nom du champ ou de l'entité
    controllers: list[str]  # contrôleurs qui l'utilisent
    count: int
    contexts: list[str]     # fragments de contexte (pour le PO)


@dataclass
class CommonDependency:
    """Service tiers utilisé dans plusieurs contrôleurs."""
    name: str
    dep_type: str
    controllers: list[str]
    count: int


@dataclass
class CodeDivergence:
    """Constante/code métier utilisé avec des flag_types différents selon le contrôleur."""
    code: str                      # ex: 'TP2'
    usages: list[tuple[str, str]]  # [(controller, flag_type), ...]
    examples: list[str]            # fragments représentatifs (max 2)


@dataclass
class DecisionGap:
    """Gap de logique nécessitant un arbitrage PO."""
    condition_fragment: str   # condition technique brute
    condition_business: str   # formulation métier (question du flag)
    controller: str
    location: str
    flag_type: str = "missing_branch"
    flag_id: str = ""
    confidence: float = 0.0   # confiance LLM (0 si pas d'insight)
    source_file: str = ""     # nom du fichier PHP source
    source_line: Optional[int] = None
    method_name: str = ""     # méthode PHP contenant le flag
    method_original_name: str = ""
    context_lines: Optional[str] = None
    impact_category: str = ImpactCategory.LOGIC_GAP.value


@dataclass
class CriticalMethod:
    """Méthode à risque critique (risk_score > 70)."""
    controller: str
    method_name: str
    risk_score: float
    risk_details: dict


@dataclass
class ImpactRow:
    """Ligne de la matrice de non-régression : méthode critique + méthodes corrélées."""
    method_name: str
    controller: str
    pattern: str        # flag_type dominant de la méthode
    correlated: list    # list of (controller, method_name)
    risk_label: str


@dataclass
class ControllerSummary:
    """Résumé santé d'un contrôleur."""
    controller_name: str
    source_file: str
    actions: int
    risk_count: int
    gap_count: int
    unmapped_deps: int
    health_score: float       # 0-100


@dataclass
class DeadCodeEntry:
    """Méthode suspectée code mort (jamais appelée) — détection #4."""
    controller: str
    method: str               # original_name (ex: getFooBar)
    source_file: str
    source_line: Optional[int]


@dataclass
class AggregatedInsights:
    """Synthèse transverse de l'ensemble du périmètre analysé."""
    controllers: list[str] = field(default_factory=list)
    total_actions: int = 0
    total_flags: int = 0
    total_insights: int = 0

    duplicate_rules: list[DuplicateRule] = field(default_factory=list)
    glossary: list[GlossaryEntry] = field(default_factory=list)
    magic_glossary: list[GlossaryEntry] = field(default_factory=list)
    common_deps: list[CommonDependency] = field(default_factory=list)
    code_divergences: list[CodeDivergence] = field(default_factory=list)
    decision_gaps: list[DecisionGap] = field(default_factory=list)  # tous types, triés par impact
    all_flags: list[DecisionGap] = field(default_factory=list)      # tous types, pour top-5 PO
    controller_summaries: list[ControllerSummary] = field(default_factory=list)

    health_score: Optional[float] = None    # score global 0-100 ; None = N/A (rien analyse)
    risk_count: int = 0
    gap_count: int = 0
    dep_count: int = 0

    critical_count: int = 0     # flags CRITICAL_CORRUPTION
    overload_count: int = 0     # flags API_OVERLOAD
    logic_gap_count: int = 0    # flags LOGIC_GAP

    critical_methods: list = field(default_factory=list)  # list[CriticalMethod]
    impact_matrix: list = field(default_factory=list)     # list[ImpactRow]
    dead_code: list = field(default_factory=list)         # list[DeadCodeEntry]

    total_usage: Optional[TokenUsage] = None

    bug_grid_run: int = 0                                    # contrôleurs dont la grille de bugs a été lancée
    bug_grid_incomplete: list = field(default_factory=list)  # contrôleurs dont la grille est incomplète
    bug_findings_total: int = 0


# =============================================================================
# Agrégateur
# =============================================================================

class BusinessAggregator:
    """Synthétise un ensemble d'IRSchema en AggregatedInsights."""

    def aggregate(
        self,
        irs: list[IRSchema],
        usages: Optional[list[Optional[TokenUsage]]] = None,
    ) -> AggregatedInsights:
        result = AggregatedInsights()

        result.controllers = [ir.metadata.controller_name for ir in irs]
        result.total_actions = sum(len(ir.entry_points) for ir in irs)
        result.total_flags = sum(len(ir.flags) for ir in irs)
        result.total_insights = sum(len(ir.llm_insights) for ir in irs)

        result.duplicate_rules = self._find_duplicate_rules(irs)
        result.glossary = self._build_glossary(irs)
        result.magic_glossary = self._build_magic_glossary(irs)
        result.common_deps = self._map_common_deps(irs)
        result.code_divergences = self._detect_code_divergences(irs)
        result.decision_gaps = self._collect_decision_gaps(irs)
        result.all_flags = self._collect_all_flags(irs)
        result.controller_summaries = self._build_summaries(irs)
        result.critical_methods = self._collect_critical_methods(irs)
        result.impact_matrix = self._build_impact_matrix(irs)
        result.dead_code = self._collect_dead_code(irs)

        result.risk_count = sum(
            len([f for f in ir.flags if f.type == "security_risk"]) for ir in irs
        )
        result.gap_count = sum(
            len([f for f in ir.flags if f.type == "missing_branch"]) for ir in irs
        )
        result.dep_count = sum(
            len([f for f in ir.flags if f.type == "unmapped_dep"]) for ir in irs
        )
        result.health_score = self._compute_health(result)

        result.bug_grid_run = sum(1 for ir in irs if ir.bug_check_status)
        result.bug_grid_incomplete = [
            ir.metadata.controller_name for ir in irs if ir.bug_check_status == "incomplete"
        ]
        result.bug_findings_total = sum(len(ir.bug_findings) for ir in irs)

        result.critical_count = sum(
            1 for f in result.all_flags if f.impact_category == ImpactCategory.CRITICAL_CORRUPTION.value
        )
        result.overload_count = sum(
            1 for f in result.all_flags if f.impact_category == ImpactCategory.API_OVERLOAD.value
        )
        result.logic_gap_count = sum(
            1 for f in result.all_flags if f.impact_category == ImpactCategory.LOGIC_GAP.value
        )

        if usages:
            result.total_usage = self._aggregate_usage(
                [u for u in usages if u is not None]
            )

        return result

    # -------------------------------------------------------------------------
    # 1. Logiques dupliquées
    # -------------------------------------------------------------------------

    def _find_duplicate_rules(self, irs: list[IRSchema]) -> list[DuplicateRule]:
        """Groupe les insights LLM dont la règle métier normalisée est identique."""
        key_map: dict[str, list[tuple[str, str]]] = {}  # key -> [(controller, rule)]

        for ir in irs:
            controller = ir.metadata.controller_name
            for insight in ir.llm_insights:
                if insight.business_rule.startswith("[Erreur"):
                    continue
                key = _normalize_rule(insight.business_rule)
                if key not in key_map:
                    key_map[key] = []
                key_map[key].append((controller, insight.business_rule))

        duplicates = []
        for key, occurrences in key_map.items():
            controllers = list({c for c, _ in occurrences})
            if len(controllers) >= 2:
                duplicates.append(DuplicateRule(
                    rule_key=key,
                    example_rule=occurrences[0][1],
                    controllers=controllers,
                    count=len(controllers),
                ))

        return sorted(duplicates, key=lambda d: d.count, reverse=True)

    # -------------------------------------------------------------------------
    # 2. Glossaire unifié
    # -------------------------------------------------------------------------

    def _build_glossary(self, irs: list[IRSchema]) -> list[GlossaryEntry]:
        """Extrait les noms de champs POST et colonnes SQL à travers tous les IR."""
        field_map: dict[str, dict] = {}  # field_name -> {controllers, contexts}

        for ir in irs:
            controller = ir.metadata.controller_name
            for flag in ir.flags:
                if flag.type != "security_risk":
                    continue
                # Extraire les champs POST
                for m in re.finditer(r"\$_POST\s*\[\s*'(\w+)'", flag.fragment):
                    fname = m.group(1)
                    if fname not in field_map:
                        field_map[fname] = {"controllers": set(), "contexts": []}
                    field_map[fname]["controllers"].add(controller)
                    if flag.fragment not in field_map[fname]["contexts"]:
                        field_map[fname]["contexts"].append(flag.fragment[:80])

            # Extraire les colonnes dans les opérations DB
            for op in ir.operations:
                if not op.details:
                    continue
                for m in re.finditer(r"WHERE\s+(\w+)\s*=", op.details, re.IGNORECASE):
                    col = m.group(1).lower()
                    if col in ("id", "1") or len(col) <= 1:
                        continue
                    if col not in field_map:
                        field_map[col] = {"controllers": set(), "contexts": []}
                    field_map[col]["controllers"].add(controller)

        entries = []
        for fname, data in sorted(field_map.items()):
            controllers = sorted(data["controllers"])
            entries.append(GlossaryEntry(
                field_name=fname,
                controllers=controllers,
                count=len(controllers),
                contexts=data["contexts"][:3],
            ))

        return sorted(entries, key=lambda e: e.count, reverse=True)

    # -------------------------------------------------------------------------
    # 2b. Glossaire des termes métier (constantes, variables business)
    # -------------------------------------------------------------------------

    def _build_magic_glossary(self, irs: list[IRSchema]) -> list[GlossaryEntry]:
        """Extrait les constantes et variables métier depuis les flags."""
        term_map: dict[str, dict] = {}

        def _add(term: str, ctrl: str, frag: str) -> None:
            if term.lower() in _GLOSSARY_GENERIC or len(term) < 3:
                return
            if term not in term_map:
                term_map[term] = {"controllers": set(), "contexts": []}
            term_map[term]["controllers"].add(ctrl)
            if frag and frag[:60] not in term_map[term]["contexts"]:
                term_map[term]["contexts"].append(frag[:60])

        for ir in irs:
            ctrl = ir.metadata.controller_name
            for flag in ir.flags:
                if flag.type not in ("magic_value", "missing_branch"):
                    continue
                frag = flag.fragment
                # Valeurs UPPERCASE comparées : == 'DSLAM', == 'GTR'
                for m in re.finditer(r"(?:==|!=|!==|===)\s*['\"]([A-Z][A-Z0-9_]{2,})['\"]", frag):
                    _add(m.group(1), ctrl, frag)
                # Clés de tableau UPPERCASE : ['GTR'], ['KEY_MANUEL']
                for m in re.finditer(r"\['([A-Z][A-Z0-9_]{2,})'\]", frag):
                    _add(m.group(1), ctrl, frag)
                # Constantes de classe : self::DSLAM
                for m in re.finditer(r"self::([A-Z][A-Z0-9_]{2,})", frag):
                    _add(m.group(1), ctrl, frag)
                # Variables camelCase métier (≥ 5 chars)
                for m in re.finditer(r"\$([a-z][a-z0-9]*[A-Z][a-zA-Z0-9]*)", frag):
                    var = m.group(1)
                    if len(var) >= 5 and var.lower() not in _GLOSSARY_GENERIC:
                        _add(var, ctrl, frag)

        entries = []
        for term, data in sorted(term_map.items()):
            controllers = sorted(data["controllers"])
            if len(controllers) >= 2:
                entries.append(GlossaryEntry(
                    field_name=term,
                    controllers=controllers,
                    count=len(controllers),
                    contexts=data["contexts"][:2],
                ))
        return sorted(entries, key=lambda e: (-e.count, e.field_name))

    # -------------------------------------------------------------------------
    # 2c. Divergences d'usage des codes partagés
    # -------------------------------------------------------------------------

    def _detect_code_divergences(self, irs: list[IRSchema]) -> list[CodeDivergence]:
        """Détecte les constantes utilisées avec des flag_types différents selon le contrôleur.

        Un même code `TP2` traité comme `hardcoded_situation_code` dans A et comme
        `magic_value` dans B indique une sémantique ambiguë à résoudre avant migration.
        """
        # code → list of (controller, flag_type, fragment)
        code_map: dict[str, list[tuple[str, str, str]]] = {}

        _CANDIDATE_TYPES = {"magic_value", "hardcoded_situation_code", "missing_branch"}

        for ir in irs:
            ctrl = ir.metadata.controller_name
            for flag in ir.flags:
                if flag.type not in _CANDIDATE_TYPES:
                    continue
                frag = flag.fragment
                literals: set[str] = set()
                for m in re.finditer(r"(?:==|!=|!==|===)\s*['\"]([A-Z][A-Z0-9_]{2,})['\"]", frag):
                    literals.add(m.group(1))
                for m in re.finditer(r"\['([A-Z][A-Z0-9_]{2,})'\]", frag):
                    literals.add(m.group(1))
                for m in re.finditer(r"self::([A-Z][A-Z0-9_]{2,})", frag):
                    literals.add(m.group(1))

                for lit in literals:
                    if lit.lower() in _GLOSSARY_GENERIC:
                        continue
                    if lit not in code_map:
                        code_map[lit] = []
                    code_map[lit].append((ctrl, str(flag.type), frag[:80]))

        divergences = []
        for code, entries in code_map.items():
            controllers = {c for c, _, _ in entries}
            flag_types = {ft for _, ft, _ in entries}
            if len(controllers) < 2 or len(flag_types) < 2:
                continue
            seen: set[tuple[str, str]] = set()
            unique_usages: list[tuple[str, str]] = []
            examples: list[str] = []
            for ctrl, ft, frag in entries:
                key = (ctrl, ft)
                if key not in seen:
                    seen.add(key)
                    unique_usages.append((ctrl, ft))
                if len(examples) < 2 and frag not in examples:
                    examples.append(frag)
            divergences.append(CodeDivergence(code=code, usages=unique_usages, examples=examples))

        return sorted(divergences, key=lambda d: (-len(d.usages), d.code))

    # -------------------------------------------------------------------------
    # 3. Dépendances communes
    # -------------------------------------------------------------------------

    def _map_common_deps(self, irs: list[IRSchema]) -> list[CommonDependency]:
        """Cartographie les dépendances legacy les plus sollicitées."""
        dep_map: dict[str, dict] = {}

        for ir in irs:
            controller = ir.metadata.controller_name
            for dep in ir.dependencies:
                if dep.suggested_symfony is not None:
                    continue  # dépendances déjà mappées, pas d'intérêt ici
                if dep.name not in dep_map:
                    dep_map[dep.name] = {"type": dep.type, "controllers": set()}
                dep_map[dep.name]["controllers"].add(controller)

        result = []
        for name, data in dep_map.items():
            controllers = sorted(data["controllers"])
            result.append(CommonDependency(
                name=name,
                dep_type=data["type"],
                controllers=controllers,
                count=len(controllers),
            ))

        return sorted(result, key=lambda d: d.count, reverse=True)

    # -------------------------------------------------------------------------
    # 4. Gaps de décision
    # -------------------------------------------------------------------------

    def _collect_decision_gaps(self, irs: list[IRSchema]) -> list[DecisionGap]:
        """Collecte tous les flags (tous types), triés par sévérité d'impact."""
        _priority = {
            ImpactCategory.CRITICAL_CORRUPTION.value: 0,
            ImpactCategory.API_OVERLOAD.value: 1,
            ImpactCategory.LOGIC_GAP.value: 2,
        }
        gaps = []
        for ir in irs:
            controller = ir.metadata.controller_name
            source_file = str(ir.metadata.source_file)
            confidence_map = {ins.flag_id: ins.confidence for ins in ir.llm_insights}
            for flag in ir.flags:
                gaps.append(DecisionGap(
                    condition_fragment=flag.fragment,
                    condition_business=flag.question,
                    controller=controller,
                    location=flag.location,
                    flag_type=flag.type,
                    flag_id=flag.id,
                    confidence=confidence_map.get(flag.id, 0.0),
                    source_file=source_file,
                    source_line=flag.source_line,
                    method_name=flag.method_name or "",
                    method_original_name=flag.method_original_name or "",
                    context_lines=flag.context_lines,
                    impact_category=flag.impact_category.value,
                ))
        return sorted(gaps, key=lambda g: _priority.get(g.impact_category, 3))

    def _collect_all_flags(self, irs: list[IRSchema]) -> list[DecisionGap]:
        """Collecte tous les flags (tous types) avec leur confiance LLM, pour le top-5 PO."""
        flags = []
        for ir in irs:
            controller = ir.metadata.controller_name
            source_file = str(ir.metadata.source_file)
            confidence_map = {ins.flag_id: ins.confidence for ins in ir.llm_insights}
            for flag in ir.flags:
                flags.append(DecisionGap(
                    condition_fragment=flag.fragment,
                    condition_business=flag.question,
                    controller=controller,
                    location=flag.location,
                    flag_type=flag.type,
                    flag_id=flag.id,
                    confidence=confidence_map.get(flag.id, 0.0),
                    source_file=source_file,
                    source_line=flag.source_line,
                    method_name=flag.method_name or "",
                    method_original_name=flag.method_original_name or "",
                    context_lines=flag.context_lines,
                    impact_category=flag.impact_category.value,
                ))
        return flags

    # -------------------------------------------------------------------------
    # 5. Méthodes à risque critique
    # -------------------------------------------------------------------------

    def _collect_critical_methods(self, irs: list[IRSchema]) -> list[CriticalMethod]:
        critical = []
        for ir in irs:
            controller = ir.metadata.controller_name
            for ep in ir.entry_points:
                if ep.critical_risk and ep.risk_score is not None:
                    critical.append(CriticalMethod(
                        controller=controller,
                        method_name=ep.name,
                        risk_score=ep.risk_score,
                        risk_details=ep.risk_details or {},
                    ))
        return sorted(critical, key=lambda m: m.risk_score, reverse=True)

    def _collect_dead_code(self, irs: list[IRSchema]) -> list[DeadCodeEntry]:
        """Méthodes suspectées code mort (#4). N'a d'effet que si le pipeline a
        renseigné dead_code_suspected via un call graph — sinon liste vide."""
        dead = []
        for ir in irs:
            controller = ir.metadata.controller_name
            for ep in ir.entry_points:
                if ep.dead_code_suspected:
                    dead.append(DeadCodeEntry(
                        controller=controller,
                        method=ep.original_name or ep.name,
                        source_file=str(ir.metadata.source_file),
                        source_line=ep.start_line,
                    ))
        return sorted(dead, key=lambda d: (d.controller, d.method))

    # -------------------------------------------------------------------------
    # 5b. Matrice de non-régression MEP
    # -------------------------------------------------------------------------

    def _build_impact_matrix(self, irs: list[IRSchema]) -> list:
        """Pour chaque méthode critique, trouve les méthodes partageant le même pattern de flag."""
        _RISK_LABELS = {
            "dynamic_session_key":    "Vérifier nettoyage session",
            "external_state_dependency": "Vérifier fallback service externe",
            "strong_coupling":        "Vérifier injection services",
            "chained_api_call":       "Vérifier chaîne d'appels",
            "missing_branch":         "Vérifier branche manquante",
            "hardcoded_situation_code": "Vérifier codes situation",
            "security_risk":          "Vérifier sécurité",
        }

        # flag_type → liste unique de (controller, method_name)
        type_to_methods: dict[str, list] = {}
        for ir in irs:
            ctrl = ir.metadata.controller_name
            for flag in ir.flags:
                ft = str(flag.type)
                method = flag.method_name or ""
                if not method or method == "unknown":
                    continue
                entry = (ctrl, method)
                bucket = type_to_methods.setdefault(ft, [])
                if entry not in bucket:
                    bucket.append(entry)

        rows = []
        seen: set = set()
        for ir in irs:
            ctrl = ir.metadata.controller_name
            for ep in ir.entry_points:
                if not ep.critical_risk:
                    continue
                key = (ctrl, ep.name)
                if key in seen:
                    continue
                seen.add(key)

                # Compter les flags par type pour cette méthode
                flag_counts: dict[str, int] = {}
                for flag in ir.flags:
                    if flag.method_name == ep.name:
                        ft = str(flag.type)
                        flag_counts[ft] = flag_counts.get(ft, 0) + 1

                if not flag_counts:
                    continue

                dominant = max(flag_counts, key=lambda k: flag_counts[k])
                correlated = [
                    (c, m) for c, m in type_to_methods.get(dominant, [])
                    if (c, m) != key
                ]
                if not correlated:
                    continue

                rows.append(ImpactRow(
                    method_name=ep.name,
                    controller=ctrl,
                    pattern=dominant,
                    correlated=correlated,
                    risk_label=_RISK_LABELS.get(dominant, "Vérifier comportement"),
                ))

        return sorted(rows, key=lambda r: (-len(r.correlated), r.method_name))

    # -------------------------------------------------------------------------
    # 6. Résumés par contrôleur
    # -------------------------------------------------------------------------

    def _build_summaries(self, irs: list[IRSchema]) -> list[ControllerSummary]:
        summaries = []
        for ir in irs:
            risk = len([f for f in ir.flags if f.type == "security_risk"])
            gap = len([f for f in ir.flags if f.type == "missing_branch"])
            dep = len([f for f in ir.flags if f.type == "unmapped_dep"])
            score = max(0.0, 100.0 - min(risk * 4, 30) - min(gap * 2, 40) - min(dep * 2, 20))
            summaries.append(ControllerSummary(
                controller_name=ir.metadata.controller_name,
                source_file=ir.metadata.source_file,
                actions=len(ir.entry_points),
                risk_count=risk,
                gap_count=gap,
                unmapped_deps=dep,
                health_score=round(score, 1),
            ))
        return sorted(summaries, key=lambda s: s.health_score)

    # -------------------------------------------------------------------------
    # 6. Score de santé global
    # -------------------------------------------------------------------------

    @staticmethod
    def _compute_health(ins: AggregatedInsights) -> Optional[float]:
        # Rien analyse : pas de score (un 100 serait trompeur)
        if not ins.controllers or (ins.total_actions == 0 and ins.total_flags == 0):
            return None
        risk_penalty = min(ins.risk_count * 3, 30)
        gap_penalty  = min(ins.gap_count  * 2, 40)
        dep_penalty  = min(ins.dep_count  * 1, 20)
        return round(max(0.0, 100.0 - risk_penalty - gap_penalty - dep_penalty), 1)

    # -------------------------------------------------------------------------
    # 7. Cumul des usages LLM
    # -------------------------------------------------------------------------

    @staticmethod
    def _aggregate_usage(usages: list[TokenUsage]) -> Optional[TokenUsage]:
        if not usages:
            return None
        total = TokenUsage()
        for u in usages:
            total.input_tokens += u.input_tokens
            total.output_tokens += u.output_tokens
            total.cache_read_tokens += u.cache_read_tokens
            total.cache_creation_tokens += u.cache_creation_tokens
            total.skipped_flags += u.skipped_flags
            total.enriched_flags += u.enriched_flags
            total.retried_flags += u.retried_flags
            total.parse_failed_flags += u.parse_failed_flags
        return total


# =============================================================================
# Helpers
# =============================================================================

def duplicate_rules_from_details(details_dir: Path) -> list[DuplicateRule]:
    """Recalcule les règles dupliquées depuis les JSON ``details/*_business_logic.json``
    d'un job déjà terminé, sans ré-instancier ``IRSchema`` — relit juste les
    champs nécessaires (``metadata.controller_name``, ``llm_insights[].business_rule``)
    et réapplique le même algorithme que ``BusinessAggregator._find_duplicate_rules``.
    """
    key_map: dict[str, list[tuple[str, str]]] = {}
    for json_file in sorted(details_dir.glob("*_business_logic.json")):
        try:
            data = json.loads(json_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        controller = (data.get("metadata") or {}).get("controller_name", json_file.stem)
        for insight in data.get("llm_insights", []):
            rule = insight.get("business_rule", "")
            if not rule or rule.startswith("[Erreur"):
                continue
            key = _normalize_rule(rule)
            key_map.setdefault(key, []).append((controller, rule))

    duplicates = []
    for key, occurrences in key_map.items():
        controllers = list({c for c, _ in occurrences})
        if len(controllers) >= 2:
            duplicates.append(DuplicateRule(
                rule_key=key,
                example_rule=occurrences[0][1],
                controllers=controllers,
                count=len(controllers),
            ))
    return sorted(duplicates, key=lambda d: d.count, reverse=True)


def _normalize_rule(rule: str) -> str:
    """Clé de normalisation pour détecter des règles similaires."""
    clean = rule.lower()
    clean = re.sub(r'\s+', ' ', clean)
    clean = re.sub(r'[^\w\s]', '', clean)
    return clean[:60].strip()
