#!/usr/bin/env python3
"""
Rosetta Analyze — CLI (thin client)
====================================
La logique métier est dans services/audit_service.py.
Ce fichier : parsing des arguments + affichage console + orchestration de haut niveau.

Usage :
    python rosetta_analyze.py MonService.php
    python rosetta_analyze.py MonService.php --no-llm
    python rosetta_analyze.py A.php B.php --bug-check --archive
    python rosetta_analyze.py ./controllers/ --output-dir ./audit
    python rosetta_analyze.py --from-json output/Foo_business_logic.json
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from analyzers.llm_enricher import COST_UNKNOWN_LABEL
from services.audit_service import AuditOptions, AuditPipeline, do_archive, generate_archive_name


# =============================================================================
# Affichage console (SRP : uniquement le rendu)
# =============================================================================

_ALL_RULE_TYPES = [
    "missing_branch", "magic_value", "security_risk", "unmapped_dep",
    "business_logic_unclear", "side_effect", "dynamic_session_key",
    "chained_api_call", "situation_coverage", "external_state_dependency",
    "module_execution_gap", "hardcoded_situation_code",
    "empty_catch", "strong_coupling", "chained_method_call",
]


def _print_usage_summary(usage, model: str) -> None:
    if not usage:
        print("💰 Coût LLM : $0.00 (--no-llm)")
        return
    if not usage.cost_known(model):
        print(f"💰 Coût LLM : {COST_UNKNOWN_LABEL} (aucun tarif pour « {model} ») "
              f"— {usage.input_tokens:,} tokens in / {usage.output_tokens:,} out")
        return
    _, _, cache_economy = usage.costs(model)
    print(f"💰 Coût LLM estimé : {usage.cost_label(model)}")
    if usage.cache_read_tokens:
        print(f"⚡ Tokens cache : {usage.cache_read_tokens:,} (économie : ~${cache_economy:.4f})")


def _print_debug_rules(irs: list) -> None:
    print("\n=== Debug règles ===")
    totals: dict[str, int] = {t: 0 for t in _ALL_RULE_TYPES}
    for ir in irs:
        for flag in ir.flags:
            key = str(flag.type)
            totals[key] = totals.get(key, 0) + 1
    for rule, count in totals.items():
        status = "✅" if count > 0 else "⬜"
        note = " — aucun pattern détecté" if count == 0 else ""
        print(f"  {status} {rule:<32}: {count} flag(s){note}")
    print()


def _print_single_summary(result, model: str) -> None:
    from telemetry.performance_logger import PerformanceLogger
    ir = result.ir
    print(f"📄 4 fichiers générés")
    print(f"🤖 {len(ir.llm_insights)} insights, dont {result.parse_failed_insights} en erreur de parsing / {result.usage.skipped_flags if result.usage else 0} skippés")
    if ir.bug_check_status == "incomplete":
        print(f"⚠️  {ir.bug_check_label()}")
    elif ir.bug_findings:
        crit = sum(1 for b in ir.bug_findings if b.severity.value == "critical")
        high = sum(1 for b in ir.bug_findings if b.severity.value == "high")
        print(f"🐛 {len(ir.bug_findings)} bug(s) techniques — 🔴{crit} critical / 🟠{high} high")
    _print_usage_summary(result.usage, model)
    from telemetry.performance_logger import AuditRun
    PerformanceLogger().print_roi_line(
        AuditRun(
            timestamp="",
            filename=result.php_path.name,
            file_size_lines=result.file_size_lines,
            processing_time_seconds=result.processing_time_seconds,
            model_used="--no-llm" if result.usage is None else model,
            status=result.status,
        )
    )


def _print_batch_summary(batch, model: str) -> None:
    ins = batch.insights
    print()
    print("⚠️  Audit partiel" if batch.parse_failed_insights else "✅ Audit terminé")
    print(f"📁 {len(batch.php_paths)} contrôleur(s) analysé(s)")
    print(f"📂 Rapports détaillés : {batch.gaps_path.parent}/")
    print(f"📊 Audit global       : {batch.global_audit_path}")
    print(f"🤖 {batch.total_insights} insights, dont {batch.parse_failed_insights} en erreur de parsing")
    health = "N/A" if ins.health_score is None else f"{ins.health_score}/100"
    print(f"🏥 Score de santé global : {health}")
    print(f"🔴 CRITICAL_CORRUPTION : {ins.critical_count} flag(s) — corriger avant MEP")
    print(f"🟠 API_OVERLOAD        : {ins.overload_count} flag(s) — risque performance")
    print(f"🟡 LOGIC_GAP           : {ins.logic_gap_count} flag(s) — arbitrage PO")

    if ins.total_usage:
        _print_usage_summary(ins.total_usage, model)
    else:
        print("💰 Coût LLM : $0.00 (--no-llm)")


def _meta_cost(usage, model: str, cost_usd: float) -> str:
    if usage is not None and not usage.cost_known(model):
        return COST_UNKNOWN_LABEL
    return f"${cost_usd:.4f}" if cost_usd else "$0.00"


def _build_single_meta(result, args, model: str) -> dict:
    ir = result.ir
    gap_count = len([f for f in ir.flags if f.type == "missing_branch"])
    dep_count = len([f for f in ir.flags if f.type == "unmapped_dep"])
    risk_count = len([f for f in ir.flags if f.type == "security_risk"])
    health = max(0.0, round(100.0 - risk_count * 3 - gap_count * 4 - dep_count * 2, 1))
    cost_str = _meta_cost(result.usage, model, result.llm_cost_usd)
    return {
        "date": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "contexte": args.contexte,
        "controleurs": [ir.metadata.controller_name],
        "stats": {
            "gaps_total": gap_count,
            "services_tiers": dep_count,
            "score_sante_moyen": health,
            "cout_llm": cost_str,
        },
        "modele": "--no-llm" if args.no_llm else model,
        "mode": "--no-llm" if args.no_llm else "llm",
        "fichiers_analyses": [str(result.php_path)],
    }


def _build_batch_meta(batch, args, model: str) -> dict:
    ins = batch.insights
    cost_str = _meta_cost(ins.total_usage, model, batch.total_cost_usd)
    return {
        "date": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "contexte": args.contexte,
        "controleurs": [r.ir.metadata.controller_name for r in batch.results],
        "stats": {
            "gaps_total": ins.gap_count,
            "services_tiers": ins.dep_count,
            "score_sante_moyen": ins.health_score,
            "cout_llm": cost_str,
        },
        "modele": "--no-llm" if args.no_llm else model,
        "mode": "--no-llm" if args.no_llm else "llm",
        "fichiers_analyses": [str(p) for p in batch.php_paths],
    }


# =============================================================================
# Parsing des arguments
# =============================================================================

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Rosetta Analyze — Audit fonctionnel de contrôleurs PHP legacy"
    )
    p.add_argument("input", nargs="*", help="Fichier(s) PHP ou répertoire à analyser")
    p.add_argument("--no-llm", action="store_true", help="Mode déterministe uniquement ($0)")
    p.add_argument("--output-dir", default=".", metavar="DIR")
    p.add_argument("--model", default="claude-sonnet-4-6", help="Modèle LLM Anthropic")
    p.add_argument("--archive", action="store_true", help="Archiver dans ~/rosetta-memory/")
    p.add_argument("--contexte", default="", metavar="TEXT", help="Label pour l'archive")
    p.add_argument("--git-root", default=None, metavar="DIR")
    p.add_argument("--bug-check", action="store_true", help="Grille bugs techniques (13 catégories)")
    p.add_argument("--call-graph-root", default=None, metavar="DIR")
    p.add_argument("--views", default=None, metavar="DIR",
                   help="Répertoire de vues .phtml à analyser (XSS + effort Twig)")
    p.add_argument("--rebuild-callgraph", action="store_true")
    p.add_argument(
        "--kb-root",
        default=str(Path("~/projects/rosetta/kb").expanduser()),
        metavar="DIR",
    )
    p.add_argument("--kb-output-dir", default=None, metavar="DIR")
    p.add_argument("--kb-domain", default=None, metavar="DOMAIN")
    p.add_argument(
        "--kb-trust-medium", action="store_true",
        help="Les entrées KB medium court-circuitent le LLM (défaut : contexte prompt seulement)",
    )
    p.add_argument(
        "--oracle-config", default=None, metavar="DIR",
        help="Répertoire d'exports CSV Oracle + oracle_manifest.yaml — active le croisement code↔config",
    )
    p.add_argument("--from-json", default=None, metavar="JSON")
    p.add_argument("--retry-failed", action="store_true")
    p.add_argument("--debug-rules", action="store_true")
    p.add_argument(
        "--roi",
        action="store_true",
        help="Afficher le dashboard ROI (métriques cumulées)",
    )
    p.add_argument(
        "--dashboard",
        action="store_true",
        help="Générer dashboard.html agrégé dans --output-dir après l'analyse",
    )
    p.add_argument(
        "--map",
        action="store_true",
        help="Générer une cartographie Mermaid des enchaînements dans --output-dir",
    )
    p.add_argument(
        "--api",
        default=None,
        metavar="URL",
        help="Mode Remote : déléguer l'analyse à l'API Rosetta (ex: http://localhost:8765)",
    )
    return p


# =============================================================================
# Mode Remote — helpers
# =============================================================================

def _collect_php_files(input_paths: list[Path]) -> list[Path]:
    """Résout une liste de chemins (fichiers ou répertoires) en fichiers .php."""
    files: list[Path] = []
    for p in input_paths:
        if p.is_dir():
            files.extend(sorted(p.rglob("*.php")))
        elif p.is_file() and p.suffix.lower() == ".php":
            files.append(p)
    return files


def _print_remote_result(data: dict) -> None:
    """Affiche le résumé d'un job terminé en mode Remote."""
    if data.get("status") == "error":
        print(f"\n❌ Erreur lors de l'analyse : {data.get('error', '?')}", file=sys.stderr)
        return

    result: dict = data.get("result") or {}
    print()
    print("⚠️  Analyse partielle (mode Remote)" if data.get("status") == "partial"
          else "✅ Analyse terminée (mode Remote)")
    print(f"📁 {result.get('total_files', 0)} fichier(s) analysé(s)")
    print(f"🤖 {result.get('total_insights', 0)} insights, dont "
          f"{result.get('parse_failed_insights', 0)} en erreur de parsing")
    health = result.get("health_score")
    if health is not None:
        print(f"🏥 Score de santé : {health}/100")
    print(f"💰 Coût LLM estimé : ${result.get('total_cost_usd', 0.0):.4f}")
    print(f"⏱  Temps total    : {result.get('processing_time_seconds', 0.0):.1f}s")

    for f in result.get("files", []):
        icon = "✅" if f.get("status") in ("success", "no_llm") else "⚠️ "
        print(
            f"  {icon} {f.get('filename')} "
            f"— {f.get('insights_total', 0)} insights, "
            f"{f.get('flags_total', 0)} flags"
        )


def _propose_open_reports(output_dir: str) -> None:
    """Propose d'ouvrir le répertoire de sortie dans le gestionnaire de fichiers."""
    print(f"\n📂 Rapports disponibles → {output_dir}")
    try:
        answer = input("   Ouvrir le répertoire ? [o/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return
    if answer in ("o", "oui", "y", "yes"):
        import shutil
        import subprocess
        opener = shutil.which("xdg-open") or shutil.which("open")
        if opener:
            subprocess.Popen([opener, output_dir])  # noqa: S603
        else:
            print(f"   (Ouvrir manuellement : {output_dir})")


def _main_remote(args) -> None:
    """Exécution en mode Remote — délègue à RosettaClient, pas de pipeline local."""
    if not args.input:
        print("Erreur : input requis en mode --api (fichier PHP ou répertoire)", file=sys.stderr)
        sys.exit(1)

    input_paths = [Path(p) for p in args.input]
    for p in input_paths:
        if not p.exists():
            print(f"Erreur : chemin introuvable : {p}", file=sys.stderr)
            sys.exit(1)

    php_files = _collect_php_files(input_paths)
    if not php_files:
        print("Erreur : aucun fichier .php trouvé dans les chemins spécifiés", file=sys.stderr)
        sys.exit(1)

    # Import local — httpx requis uniquement ici, jamais en mode local
    from api_client import RosettaClient  # noqa: PLC0415

    client = RosettaClient(args.api)
    data = client.run(
        php_files,
        no_llm=args.no_llm,
        model=args.model,
        bug_check=args.bug_check,
        kb_root=Path(args.kb_root).expanduser() if args.kb_root else None,
        call_graph_root=(
            Path(args.call_graph_root).expanduser() if args.call_graph_root else None
        ),
        contexte=args.contexte,
    )

    _print_remote_result(data)

    if data.get("status") in ("success", "partial"):
        output_dir = (data.get("result") or {}).get("output_dir")
        if output_dir:
            _propose_open_reports(output_dir)


# =============================================================================
# Point d'entrée
# =============================================================================

def main() -> None:
    args = _build_parser().parse_args()

    # ── Dashboard ROI seul ───────────────────────────────────────────────────
    if args.roi:
        from telemetry.performance_logger import PerformanceLogger
        PerformanceLogger().print_summary()
        return

    # ── Mode Remote (--api) — aucune dépendance locale requise ─────────────────
    if args.api:
        _main_remote(args)
        return

    output_dir = Path(args.output_dir)

    try:
        options = AuditOptions(
            no_llm=args.no_llm,
            model=args.model,
            bug_check=args.bug_check,
            call_graph_root=Path(args.call_graph_root).expanduser() if args.call_graph_root else None,
            rebuild_callgraph=args.rebuild_callgraph,
            kb_root=Path(args.kb_root).expanduser() if args.kb_root else None,
            kb_output_dir=Path(args.kb_output_dir).expanduser() if args.kb_output_dir else None,
            kb_domain=args.kb_domain,
            kb_trust_medium=args.kb_trust_medium,
            oracle_config_dir=(
                Path(args.oracle_config).expanduser() if args.oracle_config else None
            ),
            views_root=Path(args.views).expanduser() if args.views else None,
            git_root=Path(args.git_root) if args.git_root else None,
        )
    except EnvironmentError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)

    pipeline = AuditPipeline(options)
    pipeline.setup()

    # ── Mode --from-json ─────────────────────────────────────────────────────
    if args.from_json:
        pipeline.regen_from_json(
            Path(args.from_json), output_dir, retry_failed=args.retry_failed
        )
        return

    if not args.input:
        print("Erreur : input requis (sauf avec --from-json ou --roi)", file=sys.stderr)
        sys.exit(1)

    input_paths = [Path(p) for p in args.input]
    for p in input_paths:
        if not p.exists():
            print(f"Erreur : chemin introuvable : {p}", file=sys.stderr)
            sys.exit(1)

    php_files = pipeline.resolve_inputs(input_paths)
    if not php_files:
        print(f"Erreur : aucun fichier .php trouvé dans les chemins spécifiés", file=sys.stderr)
        sys.exit(1)

    # Auto-inférer kb_domain depuis le nom du fichier unique
    if not options.kb_domain and len(php_files) == 1:
        options.kb_domain = php_files[0].stem

    # ── Fichier unique ───────────────────────────────────────────────────────
    if len(php_files) == 1:
        output_dir.mkdir(parents=True, exist_ok=True)
        print(f"\n📄 Analyse : {php_files[0].name}")
        result = pipeline.run_single(php_files[0], output_dir)
        print()
        print("✅ Analyse terminée")
        _print_single_summary(result, options.model)

        if args.archive:
            meta = _build_single_meta(result, args, options.model)
            archive_name = generate_archive_name(meta["controleurs"])
            archive_dir = do_archive(output_dir, archive_name, meta)
            print(f"📦 Archivé → {archive_dir}")

        if args.debug_rules:
            _print_debug_rules([result.ir])

        if args.oracle_config:
            _generate_oracle_crossref(
                Path(args.oracle_config).expanduser(), [result.ir], output_dir
            )

        if args.dashboard:
            _generate_dashboard(output_dir)

        if args.map:
            _generate_enchainement_map(output_dir)
        return

    # ── Mode batch ───────────────────────────────────────────────────────────
    batch = pipeline.run_batch(php_files, output_dir)
    _print_batch_summary(batch, options.model)

    if args.archive:
        meta = _build_batch_meta(batch, args, options.model)
        archive_name = generate_archive_name(meta["controleurs"])
        archive_dir = do_archive(output_dir, archive_name, meta)
        print(f"📦 Archivé → {archive_dir}")

    if args.debug_rules:
        _print_debug_rules([r.ir for r in batch.results])

    if args.oracle_config:
        _generate_oracle_crossref(
            Path(args.oracle_config).expanduser(),
            [r.ir for r in batch.results], output_dir,
        )

    if args.dashboard:
        _generate_dashboard(output_dir)

    if args.map:
        _generate_enchainement_map(output_dir)


def _generate_enchainement_map(output_dir: Path) -> None:
    from generators.enchainement_map_generator import _load_relations, generate_md, generate_service_maps
    relations = _load_relations(output_dir)
    md = generate_md(relations, title="Cartographie des enchaînements")
    map_path = output_dir / "enchainement_map.md"
    map_path.write_text(md, encoding="utf-8")
    print(f"      🗺  Carte enchaînements → {map_path}")
    maps_dir = output_dir / "maps"
    written = generate_service_maps(relations, maps_dir)
    print(f"      🗂  Cartes par service → {maps_dir}/ ({len(written)} fichiers)")


def _generate_oracle_crossref(oracle_dir: Path, irs: list, output_dir: Path) -> None:
    """Rapport _crossref.md + transitions config pour la carte Mermaid."""
    import json

    from analyzers.config_crossref import (
        ConfigCrossref, build_report, collect_code_tokens, detect_conflicts, to_relations,
    )
    from extractors.oracle_config_extractor import MANIFEST_NAME, OracleConfigExtractor

    manifest = oracle_dir / MANIFEST_NAME
    if not manifest.exists():
        print(f"⚠  Manifeste Oracle introuvable : {manifest}")
        return

    rows = OracleConfigExtractor(manifest).extract(oracle_dir)
    xref = ConfigCrossref(rows)
    config_hits = sum(1 for ir in irs for f in ir.flags if f.resolved_by_config)
    tokens = collect_code_tokens(irs, extra_json_dir=output_dir)

    # Transitions config → JSON relations (ramassé par --map) + conflits
    cfg_rels = to_relations(rows)
    code_rels: list[dict] = []
    for f in sorted(output_dir.glob("*_business_logic.json")):
        if f.name == "oracle_config_business_logic.json":
            continue
        try:
            code_rels.extend(
                json.loads(f.read_text(encoding="utf-8")).get("relations", [])
            )
        except Exception:
            pass
    conflicts = detect_conflicts(code_rels, cfg_rels)
    if cfg_rels:
        (output_dir / "oracle_config_business_logic.json").write_text(
            json.dumps({"relations": cfg_rels}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    report_path = output_dir / "_crossref.md"
    report_path.write_text(
        build_report(xref, tokens, config_hits=config_hits, conflicts=conflicts),
        encoding="utf-8",
    )
    suffix = f" — ⚠ {len(conflicts)} conflit(s) code↔config" if conflicts else ""
    print(f"      🔀 Croisement code↔config → {report_path}{suffix}")


def _generate_dashboard(output_dir: Path) -> None:
    from generators.dashboard_generator import DashboardGenerator
    gen = DashboardGenerator()
    html = gen.generate(
        ir_dir=output_dir,
        impact_index=output_dir / "_impact_index.json",
    )
    dash_path = output_dir / "dashboard.html"
    dash_path.write_text(html, encoding="utf-8")
    print(f"      🖥  Dashboard → {dash_path}")


if __name__ == "__main__":
    main()
