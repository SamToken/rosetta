"""
SQL Map Generator — carte SQL cross-fichier (#7)
================================================
Agrège les faits SQL (analyzers.sql_analyzer) des opérations d'un run en une
carte : tables lues/écrites par fichier et par méthode, jointures, alertes.

Déterministe, zéro LLM, zéro accès base. Best-effort (regex).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from analyzers.sql_analyzer import parse_sql, SqlFacts
from analyzers.doctrine_hints import suggest_associations, AssociationHint

# Un lookup KB : token → dict (format to_enricher_dict), ou None si pas de KB.
KbLookup = Callable[[str], dict]


def _method_for_line(source_line, entry_points) -> str:
    if source_line:
        for ep in entry_points:
            if ep.start_line and ep.end_line and ep.start_line <= source_line <= ep.end_line:
                return ep.original_name or ep.name
    return "?"


def _bare_column(col: str) -> str:
    """'a.statut' → 'statut' ; 'C_TYP_FLX' → 'C_TYP_FLX'. Les fiches KB
    stockent le nom de colonne nu, pas qualifié par un alias."""
    return col.rsplit(".", 1)[-1]


class SqlMapGenerator:
    def generate(self, irs: list[Any], kb_lookup: Optional[KbLookup] = None) -> str:
        blocks: list[str] = []
        all_tables_read: set[str] = set()
        all_tables_written: set[str] = set()
        total_joins = 0

        def _kb_hit(token: str) -> Optional[tuple[str, str]]:
            """(label, confiance) si le token est connu du KB avec un label, sinon None."""
            if not kb_lookup or not token:
                return None
            res = kb_lookup(token) or {}
            if res.get("found") and res.get("label"):
                return res["label"], res.get("confiance") or "inferred"
            return None

        for ir in irs:
            class_full = Path(ir.metadata.source_file).stem
            f_read: set[str] = set()
            f_write: set[str] = set()
            f_joins: set[str] = set()
            star = 0
            outer = 0
            # méthode → (lues, écrites)
            by_method: dict[str, tuple[set[str], set[str]]] = {}
            # méthode → colonnes touchées (SELECT + filtres WHERE/ON)
            by_method_cols: dict[str, set[str]] = {}
            # colonnes du fichier (noms nus) pour l'annotation KB
            f_cols: set[str] = set()
            # associations Doctrine candidates, dédupliquées par clé métier
            f_assoc: dict[tuple[str, str, str, str], AssociationHint] = {}

            for op in ir.operations:
                facts = parse_sql(op.details or "")
                if facts.is_empty and not facts.select_star:
                    continue
                f_read.update(facts.tables_read)
                f_write.update(facts.tables_written)
                f_joins.update(facts.joins)
                star += 1 if facts.select_star else 0
                outer += 1 if facts.oracle_outer_join else 0
                for h in suggest_associations(facts):
                    f_assoc.setdefault(
                        (h.owning_table, h.inverse_table, h.fk_column, h.ref_column), h)
                meth = _method_for_line(op.source_line, ir.entry_points)
                r, w = by_method.setdefault(meth, (set(), set()))
                r.update(facts.tables_read)
                w.update(facts.tables_written)
                by_method_cols.setdefault(meth, set()).update(
                    facts.columns + facts.where_columns)
                f_cols.update(_bare_column(c)
                              for c in facts.columns + facts.where_columns)

            if not (f_read or f_write):
                continue

            all_tables_read.update(f_read)
            all_tables_written.update(f_write)
            total_joins += len(f_joins)

            lines = [f"## {class_full}", ""]
            if f_read:
                lines.append(f"**Tables lues** : {', '.join(f'`{t}`' for t in sorted(f_read))}")
            if f_write:
                lines.append(f"**Tables écrites** : {', '.join(f'`{t}`' for t in sorted(f_write))}")
            if f_joins:
                lines.append("**Jointures** :")
                for j in sorted(f_joins):
                    lines.append(f"- `{j}`")
            alerts = []
            if star:
                alerts.append(f"`SELECT *` ×{star}")
            if outer:
                alerts.append(f"jointure externe Oracle `(+)` ×{outer}")
            if alerts:
                lines.append(f"⚠️ {' · '.join(alerts)}")
            # méthodes → tables
            meth_lines = []
            for meth, (r, w) in sorted(by_method.items()):
                parts = []
                if r:
                    parts.append("lit " + ", ".join(f"`{t}`" for t in sorted(r)))
                if w:
                    parts.append("écrit " + ", ".join(f"`{t}`" for t in sorted(w)))
                if parts:
                    meth_lines.append(f"- `{meth}()` : {' ; '.join(parts)}")
                    cols = by_method_cols.get(meth) or set()
                    if cols:
                        meth_lines.append(
                            "  - colonnes : "
                            + ", ".join(f"`{c}`" for c in sorted(cols)))
            if meth_lines:
                lines.append("")
                lines.append("**Méthodes → tables** :")
                lines.extend(meth_lines)
            if f_assoc:
                lines.append("")
                lines.append("**Associations Doctrine (suggestions)** :")
                for h in sorted(f_assoc.values(),
                                key=lambda x: (x.owning_table, x.inverse_table)):
                    if h.directed:
                        lines.append(
                            f"- `{h.owning_table}` ⟶ `{h.inverse_table}` "
                            f"via `{h.fk_column}` → `{h.kind}` possible")
                    else:
                        lines.append(
                            f"- `{h.owning_table}` ⟷ `{h.inverse_table}` "
                            f"via `{h.fk_column} = {h.ref_column}` → association possible "
                            "(sens indéterminé)")
            # Sémantique connue du KB pour les tables/colonnes touchées
            if kb_lookup:
                kb_lines = []
                for tok in sorted(f_read | f_write) + sorted(f_cols):
                    hit = _kb_hit(tok)
                    if hit:
                        label, conf = hit
                        kb_lines.append(f"- `{tok}` : {label} _(KB {conf})_")
                if kb_lines:
                    lines.append("")
                    lines.append("**Sémantique KB** :")
                    lines.extend(kb_lines)
            lines.append("")
            blocks.append("\n".join(lines))

        header = ["# Carte SQL — tables, colonnes, jointures", ""]
        if not blocks:
            header.append("> Aucune opération SQL structurée détectée sur ce périmètre.")
            return "\n".join(header)
        header.append(
            f"> {len(all_tables_read)} table(s) lue(s), "
            f"{len(all_tables_written)} écrite(s), {total_joins} jointure(s). "
            "Extraction statique best-effort (regex, sans accès base)."
        )
        header.append("")
        header.append("---")
        header.append("")
        return "\n".join(header) + "\n".join(blocks)
