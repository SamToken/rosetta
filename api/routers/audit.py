"""Rosetta API — Router /audit (jobs d'analyse PHP).

Pattern :
    POST /audit/start  → crée un job (HTTP 202), lance en BackgroundTask
    GET  /audit/       → liste tous les jobs
    GET  /audit/roi    → dashboard ROI (métriques cumulées)
    GET  /audit/{id}   → état d'un job
    GET  /audit/{id}/duplicate-rules → règles métier dupliquées (recalculé depuis details/)
    GET  /audit/{id}/config-conflicts → conflits/orphelins code↔config Oracle

Les appels bloquants (AuditPipeline) sont délégués à asyncio.to_thread
pour ne pas bloquer l'event loop.
Persistance : SQLite via SQLAlchemy (api/database.py + api/models.py).
"""
from __future__ import annotations

import asyncio
import json
import os
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import PlainTextResponse, Response

from api.database import get_session
from api.deps import KBServiceDep
from api.models import Job, JobLog

from api.schemas import (
    AuditFileSummary,
    AuditJobResult,
    AuditStartRequest,
    ConfigConflictResponse,
    ConfigConflictsResponse,
    ConfigOrphanResponse,
    DepEdge,
    DepNode,
    DependencyGraph,
    DuplicateRuleResponse,
    FlagOut,
    JobCreatedResponse,
    JobStatusResponse,
    OutputFile,
    RecipeOut,
    ROIDayResponse,
    ROISummaryResponse,
)
from aggregators.business_aggregator import duplicate_rules_from_details
from services.audit_service import AuditOptions, AuditPipeline

router = APIRouter(prefix="/audit", tags=["Audit"])


# =============================================================================
# Helpers DB
# =============================================================================

def _job_output_dir(job_id: str) -> Path:
    import os
    base = Path(os.environ.get("ROSETTA_API_OUTPUT", "~/rosetta-data/api_jobs")).expanduser()
    return base / job_id


def _health_as_int(score: float | None) -> int | None:
    return None if score is None else round(score)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db_create_job(job_id: str) -> None:
    with get_session() as session:
        session.add(Job(id=job_id, status="queued", created_at=_now_iso()))
        session.commit()


def _db_update_status(job_id: str, status: str, **kwargs) -> None:
    """Met à jour statut + champs optionnels (started_at, finished_at, error, result_json)."""
    with get_session() as session:
        job = session.get(Job, job_id)
        if job is None:
            return
        job.status = status
        for k, v in kwargs.items():
            setattr(job, k, v)
        session.commit()


def _db_append_log(job_id: str, message: str) -> None:
    """Insère une ligne de log (idx = nombre de logs existants)."""
    with get_session() as session:
        count = session.query(JobLog).filter_by(job_id=job_id).count()
        session.add(JobLog(job_id=job_id, idx=count, message=message))
        session.commit()


def _job_to_response(job: Job, include_logs: bool = True) -> JobStatusResponse:
    result = None
    if job.result_json:
        try:
            result = AuditJobResult(**json.loads(job.result_json))
        except Exception:
            pass

    logs = [log.message for log in job.logs] if include_logs else []
    # Dashboard auto-généré à la demande — disponible dès qu'il y a des résultats
    has_dashboard = result is not None
    has_enchainement_map = (
        result is not None and (_job_output_dir(job.id) / "enchainement_map.md").exists()
    )

    return JobStatusResponse(
        job_id=job.id,
        status=job.status,  # type: ignore[arg-type]
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        logs=logs,
        error=job.error,
        result=result,
        has_dashboard=has_dashboard,
        has_enchainement_map=has_enchainement_map,
    )


# =============================================================================
# Tâche de fond
# =============================================================================

async def _execute_audit_job(
    job_id: str,
    php_files: list[Path],
    output_dir: Path,
    options: AuditOptions,
) -> None:
    """Lance AuditPipeline dans un thread pool et persiste les résultats en DB."""

    def _log(msg: str) -> None:
        _db_append_log(job_id, msg)

    _db_update_status(job_id, "running", started_at=_now_iso())

    pipeline = AuditPipeline(options, progress=_log)
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        await asyncio.to_thread(pipeline.setup)
        batch = await asyncio.to_thread(pipeline.run_batch, php_files, output_dir)

        files_summary = []
        for r in batch.results:
            flag_counts: dict[str, int] = {}
            for f in r.ir.flags:
                flag_counts[f.type] = flag_counts.get(f.type, 0) + 1
            files_summary.append(AuditFileSummary(
                filename=r.php_path.name,
                file_size_lines=r.file_size_lines,
                processing_time_seconds=r.processing_time_seconds,
                flags_total=len(r.ir.flags),
                flag_types=flag_counts,
                insights_total=len(r.ir.llm_insights),
                llm_cost_usd=r.llm_cost_usd,
                status=r.status,
            ))

        result_obj = AuditJobResult(
            total_files=len(batch.php_paths),
            total_insights=batch.total_insights,
            parse_failed_insights=batch.parse_failed_insights,
            total_cost_usd=batch.total_cost_usd,
            processing_time_seconds=batch.processing_time_seconds,
            health_score=_health_as_int(getattr(batch.insights, "health_score", None)),
            output_dir=str(output_dir),
            php_paths=[str(p) for p in batch.php_paths],
            files=files_summary,
        )
        _db_update_status(
            job_id,
            batch.status,  # "partial" si des insights sont en erreur de parsing
            result_json=result_obj.model_dump_json(),
            finished_at=_now_iso(),
        )

    except Exception as exc:
        _db_update_status(
            job_id,
            "error",
            error=str(exc),
            finished_at=_now_iso(),
        )
        _log(f"[ERREUR] {exc}")
        _log(traceback.format_exc())


# =============================================================================
# Endpoints
# =============================================================================

@router.post(
    "/start",
    status_code=202,
    response_model=JobCreatedResponse,
    summary="Lancer un job d'audit PHP",
    description=(
        "Soumet un ou plusieurs fichiers PHP à analyser. "
        "Retourne un `job_id` immédiatement (HTTP 202). "
        "Le pipeline s'exécute en arrière-plan via BackgroundTasks. "
        "Interroger `GET /audit/{job_id}` pour suivre l'avancement."
    ),
)
async def start_audit(
    request: AuditStartRequest,
    background_tasks: BackgroundTasks,
) -> JobCreatedResponse:
    # ── Résolution des chemins ─────────────────────────────────────────────
    php_files: list[Path] = []
    for raw in request.php_paths:
        p = Path(raw).expanduser().resolve()
        if not p.exists():
            raise HTTPException(status_code=422, detail=f"Chemin introuvable : {raw}")
        if p.is_dir():
            php_files.extend(sorted(p.rglob("*.php")))
        elif p.suffix.lower() == ".php":
            php_files.append(p)
        else:
            raise HTTPException(
                status_code=422,
                detail=f"Doit être un fichier .php ou un répertoire : {raw}",
            )

    if not php_files:
        raise HTTPException(status_code=422, detail="Aucun fichier .php trouvé dans les chemins fournis.")

    # ── Construction des options ───────────────────────────────────────────
    try:
        _default_kb_root = Path(
            os.environ.get("ROSETTA_KB_ROOT", "~/projects/rosetta/kb")
        ).expanduser()
        kb_root = (
            Path(request.kb_root).expanduser() if request.kb_root
            else (_default_kb_root if _default_kb_root.is_dir() else None)
        )
        options = AuditOptions(
            no_llm=request.no_llm,
            model=request.model,
            bug_check=request.bug_check if request.bug_check is not None else True,
            kb_root=kb_root,
            call_graph_root=(
                Path(request.call_graph_root).expanduser() if request.call_graph_root else None
            ),
            max_workers=min(request.max_workers, len(php_files)),
        )
    except EnvironmentError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    # ── Création du job en DB ──────────────────────────────────────────────
    job_id = str(uuid.uuid4())
    output_dir = _job_output_dir(job_id)
    _db_create_job(job_id)

    background_tasks.add_task(
        _execute_audit_job, job_id, php_files, output_dir, options
    )

    n = len(php_files)
    return JobCreatedResponse(
        job_id=job_id,
        message=f"{n} fichier(s) PHP en file — GET /audit/{job_id} pour suivre",
    )


@router.get(
    "/roi",
    response_model=ROISummaryResponse,
    summary="Dashboard ROI — métriques cumulées de tous les audits",
)
async def get_roi(
    lines_per_hour: int | None = Query(None, ge=100, le=10000, description="Lignes/heure humain (override)"),
    hourly_rate: float | None = Query(None, ge=10.0, le=500.0, description="Taux horaire €/h (override)"),
) -> ROISummaryResponse:
    from telemetry.performance_logger import PerformanceLogger

    summary = await asyncio.to_thread(PerformanceLogger().summary)
    if summary.get("total_runs", 0) == 0:
        return ROISummaryResponse(
            total_runs=0, total_lines_analyzed=0, total_human_hours_saved=0.0,
            financial_saving_eur=0.0, total_llm_cost_usd=0.0,
            total_machine_seconds=0.0, success_rate_pct=0.0,
            avg_processing_seconds=0.0, lines_per_hour_constant=lines_per_hour or 1000,
            hourly_rate_eur=hourly_rate or 75.0,
        )

    # Override paramètres de calcul si fournis
    if lines_per_hour is not None:
        total_lines = summary["total_lines_analyzed"]
        summary["total_human_hours_saved"] = round(total_lines / lines_per_hour, 1)
        summary["lines_per_hour_constant"] = lines_per_hour
    if hourly_rate is not None:
        summary["hourly_rate_eur"] = hourly_rate
    # Recalculer l'économie financière si l'un ou l'autre est overridé
    if lines_per_hour is not None or hourly_rate is not None:
        summary["financial_saving_eur"] = round(
            summary["total_human_hours_saved"] * summary["hourly_rate_eur"], 0
        )

    return ROISummaryResponse(**summary)


@router.get(
    "/roi/history",
    response_model=list[ROIDayResponse],
    summary="Évolution quotidienne des audits (N derniers jours)",
)
async def get_roi_history(
    days: int = Query(7, ge=1, le=90, description="Nombre de jours à retourner"),
) -> list[ROIDayResponse]:
    import os
    from collections import defaultdict
    from datetime import date, timedelta

    jsonl_path = Path(
        os.environ.get("ROSETTA_ROI_METRICS", "~/rosetta-data/roi_metrics.jsonl")
    ).expanduser()

    buckets: dict[str, dict] = defaultdict(
        lambda: {"runs": 0, "lines_analyzed": 0, "hours_saved": 0.0, "cost_usd": 0.0}
    )

    if jsonl_path.exists():
        for line in jsonl_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                day = row.get("timestamp", "")[:10]
                buckets[day]["runs"] += 1
                buckets[day]["lines_analyzed"] += row.get("file_size_lines", 0)
                buckets[day]["hours_saved"] += row.get("human_hours_saved", 0.0)
                buckets[day]["cost_usd"] += row.get("llm_cost_usd", 0.0)
            except (json.JSONDecodeError, KeyError):
                continue

    cutoff = date.today() - timedelta(days=days - 1)
    result: list[ROIDayResponse] = []
    for i in range(days):
        d = (cutoff + timedelta(days=i)).isoformat()
        b = buckets.get(d, {"runs": 0, "lines_analyzed": 0, "hours_saved": 0.0, "cost_usd": 0.0})
        result.append(
            ROIDayResponse(
                date=d,
                runs=b["runs"],
                lines_analyzed=b["lines_analyzed"],
                hours_saved=round(b["hours_saved"], 2),
                cost_usd=round(b["cost_usd"], 4),
            )
        )
    return result


def _output_files(output_dir: Path) -> list[OutputFile]:
    """Liste les fichiers .md générés dans output_dir, triés par pertinence."""
    if not output_dir.exists():
        return []

    def label(rel: Path) -> str:
        name = rel.name
        stem = name.replace("_business_doc.md", "").replace("_flags.md", "") \
                   .replace("_brief_po.md", "")
        if name == "global_audit.md":
            return "Audit global"
        if name == "gaps_complets.md":
            return "Gaps complets"
        if "_brief_po.md" in name:
            return f"Brief PO — {stem}" if rel.parent.name == "details" else "Brief PO"
        if "_flags.md" in name:
            return f"Flags — {stem}" if rel.parent.name == "details" else "Flags"
        if "_business_doc.md" in name:
            return f"Doc métier — {stem}" if rel.parent.name == "details" else "Doc métier"
        return name

    ORDER = ["global_audit.md", "gaps_complets.md", "_brief_po", "_flags", "_business_doc"]

    def sort_key(rel: Path) -> int:
        for i, pat in enumerate(ORDER):
            if pat in rel.name:
                return i
        return len(ORDER)

    files = sorted(output_dir.rglob("*.md"), key=lambda p: sort_key(p.relative_to(output_dir)))
    return [OutputFile(label=label(p.relative_to(output_dir)), path=str(p.relative_to(output_dir))) for p in files]


def _get_job_output_dir(job_id: str) -> Path | None:
    """Retourne l'output_dir d'un job depuis son result_json, ou None."""
    with get_session() as session:
        job = session.get(Job, job_id)
        if job is None or not job.result_json:
            return None
        try:
            result = AuditJobResult(**json.loads(job.result_json))
            return Path(result.output_dir)
        except Exception:
            return None


_ROSETTA_ROOT = Path(__file__).parent.parent.parent


@router.get(
    "/enchainement-map",
    response_class=PlainTextResponse,
    summary="Contenu du dernier enchainement_map.md généré (CLI ou job)",
)
async def get_enchainement_map(path: str = Query(default="output/enchainement_map.md")) -> str:
    """Retourne le Markdown de la carte d'enchaînements Mermaid.

    Par défaut lit output/enchainement_map.md relatif à la racine Rosetta.
    Passer ?path= pour pointer vers n'importe quel .md dans l'arbre des jobs.
    """
    candidate = (_ROSETTA_ROOT / path).resolve()
    allowed_roots = [
        _ROSETTA_ROOT.resolve(),
        Path("~/rosetta-data").expanduser().resolve(),
    ]
    if not any(str(candidate).startswith(str(r)) for r in allowed_roots):
        raise HTTPException(status_code=403, detail="Accès refusé.")
    if not candidate.exists() or candidate.suffix != ".md":
        raise HTTPException(status_code=404, detail=f"Fichier introuvable : {path}")
    return candidate.read_text(encoding="utf-8")


@router.get(
    "/maps",
    response_model=list[dict],
    summary="Lister les cartes Mermaid disponibles dans output/maps/",
)
async def list_maps() -> list[dict]:
    """Retourne la liste des cartes .md disponibles dans output/maps/.

    Chaque entrée: {"label": "AutomatisationCarte", "path": "output/maps/map_AutomatisationCarte.md"}
    """
    maps_dir = _ROSETTA_ROOT / "output" / "maps"
    if not maps_dir.exists():
        return []
    result = []
    for f in sorted(maps_dir.glob("*.md")):
        name = f.stem  # e.g. "map_AutomatisationCarte" or "_all_enchainements"
        if name.startswith("map_"):
            label = name[4:]  # strip "map_"
        elif name == "_all_enchainements":
            label = "Tous les services"
        else:
            label = name
        result.append({"label": label, "path": f"output/maps/{f.name}"})
    return result


@router.get(
    "/{job_id}/files",
    response_model=list[OutputFile],
    summary="Lister les fichiers générés par un job",
)
async def list_job_files(job_id: str) -> list[OutputFile]:
    output_dir = _get_job_output_dir(job_id)
    if output_dir is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable ou sans résultats.")
    return _output_files(output_dir)


@router.get(
    "/{job_id}/duplicate-rules",
    response_model=list[DuplicateRuleResponse],
    summary="Règles métier dupliquées entre contrôleurs, recalculées depuis les details/ du job",
)
async def get_job_duplicate_rules(job_id: str) -> list[DuplicateRuleResponse]:
    output_dir = _get_job_output_dir(job_id)
    if output_dir is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable ou sans résultats.")
    details_dir = output_dir / "details"
    if not details_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' sans répertoire details/.")
    duplicates = await asyncio.to_thread(duplicate_rules_from_details, details_dir)
    return [
        DuplicateRuleResponse(
            rule_key=d.rule_key, example_rule=d.example_rule,
            controllers=d.controllers, count=d.count,
        )
        for d in duplicates
    ]


@router.get(
    "/{job_id}/config-conflicts",
    response_model=ConfigConflictsResponse,
    summary="Conflits/orphelins code↔config Oracle (job lancé avec --oracle-config-dir)",
)
async def get_job_config_conflicts(job_id: str) -> ConfigConflictsResponse:
    output_dir = _get_job_output_dir(job_id)
    if output_dir is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable ou sans résultats.")
    conflicts_path = output_dir / "config_conflicts.json"
    if not conflicts_path.exists():
        raise HTTPException(
            status_code=404,
            detail=f"Job '{job_id}' lancé sans config Oracle (--oracle-config-dir).",
        )
    data = json.loads(conflicts_path.read_text(encoding="utf-8"))
    return ConfigConflictsResponse(
        conflicts=[
            ConfigConflictResponse(**{
                "from": c["from"], "code_targets": c["code_targets"],
                "config_target": c["config_target"], "table": c["table"],
            })
            for c in data.get("conflicts", [])
        ],
        orphans=[ConfigOrphanResponse(**o) for o in data.get("orphans", [])],
    )


@router.get(
    "/{job_id}/file",
    response_class=PlainTextResponse,
    summary="Contenu d'un fichier généré par un job",
)
async def get_job_file(job_id: str, path: str = Query(..., description="Chemin relatif depuis output_dir")) -> str:
    output_dir = _get_job_output_dir(job_id)
    if output_dir is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable ou sans résultats.")

    target = (output_dir / path).resolve()
    if not str(target).startswith(str(output_dir.resolve())):
        raise HTTPException(status_code=403, detail="Accès refusé.")
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"Fichier '{path}' introuvable.")

    return target.read_text(encoding="utf-8")


def _build_dep_graph(output_dir: Path) -> DependencyGraph:
    """Construit le graphe de dépendances depuis les *_business_logic.json du job."""
    details_dir = output_dir / "details"
    json_files = list(details_dir.glob("*_business_logic.json")) if details_dir.exists() else []
    # Fallback: chercher à la racine du job si pas de sous-dossier details
    if not json_files:
        json_files = list(output_dir.glob("*_business_logic.json"))

    nodes: dict[str, DepNode] = {}
    raw_deps: dict[str, list[dict]] = {}  # node_id → raw dep list

    for fp in json_files:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        meta = data.get("metadata", {})
        name = meta.get("controller_name") or fp.stem.replace("_business_logic", "")
        node_id = name
        nodes[node_id] = DepNode(
            id=node_id,
            label=name,
            file_type=meta.get("file_type", "unknown"),
            flags=len(data.get("flags", [])),
            confidence=float(meta.get("confidence_score", 0.0)),
            file_path=meta.get("source_file", ""),
        )
        raw_deps[node_id] = data.get("dependencies", [])

    # Index: short class name → node_id (pour le matching FQCN → nœud connu)
    short_index: dict[str, str] = {}
    for node_id in nodes:
        short_index[node_id.lower()] = node_id
        # Sans suffix : "RetablirCloturerIhmService" → "RetablirCloturerIhm"
        for suffix in ("Service", "Controller", "Repository", "Tools", "Helper", "Ajax"):
            stripped = node_id.replace(suffix, "")
            if stripped:
                short_index[stripped.lower()] = node_id

    def _resolve(dep_name: str) -> str | None:
        """Tente de trouver un nœud connu pour un nom de dépendance."""
        # 1. FQCN → nom court  (App\Tools\OceaneAssistant → OceaneAssistant)
        short = dep_name.split("\\")[-1].split("::")[-1]
        if t := short_index.get(short.lower()) or short_index.get(dep_name.lower()):
            return t
        # 2. Zend service key camelCase → strip get/set/is prefix
        #    "getOceane" → "Oceane", "retablirCloturer" → "RetablirCloturer"
        import re
        without_prefix = re.sub(r'^(get|set|is|has)[A-Z]', lambda m: m.group(0)[-1], dep_name)
        # capitalize first letter
        without_prefix = without_prefix[0].upper() + without_prefix[1:] if without_prefix else dep_name
        if t := short_index.get(without_prefix.lower()):
            return t
        # 3. Substring match : "getOceane" → cherche un nœud qui contient "oceane"
        key_lower = dep_name.lower().lstrip("get").lstrip("set")
        if len(key_lower) >= 4:
            for idx_key, node_id in short_index.items():
                if key_lower in idx_key:
                    return node_id
        return None

    edges: list[DepEdge] = []
    seen_edges: set[tuple] = set()

    for src_id, deps in raw_deps.items():
        for dep in deps:
            dep_name = dep.get("name", "")
            dep_type = dep.get("type", "use")
            target_id = _resolve(dep_name)
            if target_id and target_id != src_id:
                key = (src_id, target_id)
                if key not in seen_edges:
                    seen_edges.add(key)
                    edges.append(DepEdge(source=src_id, target=target_id, dep_type=dep_type))

    return DependencyGraph(nodes=list(nodes.values()), edges=edges)


@router.get(
    "/{job_id}/dependencies",
    response_model=DependencyGraph,
    summary="Graphe de dépendances inter-fichiers d'un job",
)
async def get_job_dependencies(job_id: str) -> DependencyGraph:
    output_dir = _get_job_output_dir(job_id)
    if output_dir is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable ou sans résultats.")
    return await asyncio.to_thread(_build_dep_graph, output_dir)


@router.get(
    "/{job_id}/export/human",
    response_class=Response,
    summary="Dossier de fusion KB — entrées pertinentes pour ce job",
    description=(
        "Exporte les entrées KB (codes, règles, colonnes, vues, requêtes) "
        "dont le domaine correspond aux fichiers PHP analysés par ce job. "
        "Retourne un fichier Markdown téléchargeable."
    ),
)
async def export_job_kb_human(job_id: str, svc: KBServiceDep) -> Response:
    with get_session() as session:
        job = session.get(Job, job_id)
        if job is None or not job.result_json:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable ou sans résultats.")
        try:
            result = AuditJobResult(**json.loads(job.result_json))
        except Exception:
            raise HTTPException(status_code=500, detail="Résultat job illisible.")

    stems = list({Path(p).stem for p in result.php_paths if p})
    # domaines=[] → tout le KB inclus ; stems passés en sources pour l'en-tête du doc
    md = await asyncio.to_thread(svc.export_human, [], stems)

    filename = f"fusion_kb_{'_'.join(stems[:3])}.md" if stems else f"fusion_kb_{job_id[:8]}.md"
    return Response(
        content=md.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/",
    response_model=list[JobStatusResponse],
    summary="Lister tous les jobs (sans les logs)",
)
async def list_jobs() -> list[JobStatusResponse]:
    with get_session() as session:
        jobs = session.query(Job).order_by(Job.created_at.desc()).all()
        return [_job_to_response(j, include_logs=False) for j in jobs]


@router.delete(
    "/{job_id}",
    status_code=204,
    summary="Supprimer un job (DB + fichiers générés)",
)
async def delete_job(job_id: str) -> None:
    with get_session() as session:
        job = session.get(Job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable.")
        # Supprimer les fichiers générés si présents
        output_dir = _job_output_dir(job_id)
        session.delete(job)
        session.commit()
    if output_dir.exists():
        import shutil
        await asyncio.to_thread(shutil.rmtree, output_dir, ignore_errors=True)


@router.get(
    "/{job_id}",
    response_model=JobStatusResponse,
    summary="Statut et résultat d'un job d'audit",
)
async def get_job_status(job_id: str) -> JobStatusResponse:
    with get_session() as session:
        job = session.get(Job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable.")
        # Charger les logs dans la même session avant de fermer
        _ = job.logs
        return _job_to_response(job, include_logs=True)


def _generate_dashboard_html(output_dir: Path) -> bytes:
    """Génère ou relit le dashboard.html pour un job. Thread-safe (appelé via to_thread)."""
    dash_path = output_dir / "dashboard.html"
    if dash_path.exists():
        return dash_path.read_bytes()

    from generators.dashboard_generator import DashboardGenerator
    gen = DashboardGenerator()
    html = gen.generate(
        ir_dir=output_dir,
        impact_index=output_dir / "_impact_index.json",
    )
    dash_path.write_text(html, encoding="utf-8")
    return html.encode("utf-8")


@router.get(
    "/{job_id}/dashboard",
    summary="Dashboard HTML standalone du job (auto-généré depuis les IRs)",
    responses={
        200: {"content": {"text/html": {}}},
        404: {"description": "Job introuvable ou sans résultats"},
    },
)
async def get_job_dashboard(job_id: str) -> Response:
    """Retourne le dashboard HTML — le génère à la volée si absent."""
    output_dir = _get_job_output_dir(job_id)
    if output_dir is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable ou sans résultats.")
    content = await asyncio.to_thread(_generate_dashboard_html, output_dir)
    return Response(content=content, media_type="text/html; charset=utf-8")


def _load_flags_with_recipes(output_dir: Path) -> list[FlagOut]:
    """Charge les flags de tous les IRs du job et y associe les recettes migration."""
    from generators.migration_recipes import RecipeBook
    from ir.schema import Flag

    recipes = RecipeBook()
    result: list[FlagOut] = []

    details_dir = output_dir / "details"
    json_files = (
        list(details_dir.glob("*_business_logic.json"))
        if details_dir.exists()
        else list(output_dir.glob("*_business_logic.json"))
    )

    for json_path in sorted(json_files):
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for raw in data.get("flags", []):
            flag = Flag(
                id=raw.get("id", ""),
                type=raw.get("type", "magic_value"),
                fragment=raw.get("fragment", ""),
                location=raw.get("location", ""),
                question=raw.get("question", ""),
                source_line=raw.get("source_line"),
                method_name=raw.get("method_name"),
                impact_category=raw.get("impact_category", "LOGIC_GAP"),
            )
            recipe_obj = recipes.find(flag)
            recipe_out = None
            if recipe_obj:
                recipe_out = RecipeOut(
                    id=recipe_obj.id,
                    title=recipe_obj.title,
                    effort=recipe_obj.effort,
                    zend_pattern=recipe_obj.zend_pattern,
                    symfony_equivalent=recipe_obj.symfony_equivalent,
                    diff_before=recipe_obj.diff_before,
                    diff_after=recipe_obj.diff_after,
                    migration_notes=recipe_obj.migration_notes,
                )
            result.append(FlagOut(
                id=flag.id,
                type=flag.type,
                fragment=flag.fragment,
                location=flag.location,
                source_line=flag.source_line,
                method_name=flag.method_name,
                question=raw.get("question", ""),
                impact_category=raw.get("impact_category", ""),
                recipe=recipe_out,
            ))

    return result


@router.get(
    "/{job_id}/flags",
    response_model=list[FlagOut],
    summary="Flags du job avec recettes de migration Zend → Symfony",
)
async def get_job_flags(job_id: str) -> list[FlagOut]:
    """Retourne les flags de tous les fichiers du job, enrichis des recettes migration."""
    output_dir = _get_job_output_dir(job_id)
    if output_dir is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' introuvable ou sans résultats.")
    return await asyncio.to_thread(_load_flags_with_recipes, output_dir)


