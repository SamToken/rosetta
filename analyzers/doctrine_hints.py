"""
Doctrine Hints — inférence d'associations à partir des jointures SQL (#7 incr.2)
================================================================================
À partir des jointures structurées captées par ``sql_analyzer`` (``JoinFact`` +
``aliases``), propose des associations Doctrine candidates pour la migration
Zend→Symfony. Heuristique conservatrice : on ne tranche le sens d'une relation
que lorsqu'une colonne porte clairement la clé étrangère (``*_ID`` face à un
``ID`` nu). Sinon, l'association est signalée « sens indéterminé ».

Déterministe, best-effort, jamais affirmé : chaque suggestion est « possible ».
"""

from __future__ import annotations

from dataclasses import dataclass

from analyzers.sql_analyzer import SqlFacts


@dataclass(frozen=True)
class AssociationHint:
    """Une association Doctrine candidate déduite d'une jointure.

    ``owning_table`` porte la clé étrangère (côté ``@ManyToOne``) ;
    ``inverse_table`` est la table référencée. ``directed=False`` quand le sens
    n'a pas pu être tranché (les deux tables listées sans FK évidente)."""
    owning_table: str
    inverse_table: str
    fk_column: str
    ref_column: str
    directed: bool

    @property
    def kind(self) -> str:
        return "@ManyToOne" if self.directed else "association"


def _resolve(qualified: str, aliases: dict[str, str]) -> tuple[str, str]:
    """``'a.id'`` → ``('T_ALPHA', 'id')`` via la table d'alias ; ``'id'`` →
    ``('', 'id')`` si non qualifié. Table vide = préfixe non résolu."""
    if "." in qualified:
        prefix, _, col = qualified.partition(".")
        return aliases.get(prefix.upper(), ""), col
    return "", qualified


def _is_fk(col: str) -> bool:
    """Colonne ressemblant à une clé étrangère : ``*_ID`` (mais pas ``ID`` nu)."""
    up = col.upper()
    return up.endswith("_ID") or (up.endswith("ID") and up != "ID" and "_" in up)


def _is_pk(col: str) -> bool:
    """Colonne ressemblant à une clé primaire nue : ``ID``."""
    return col.upper() == "ID"


def suggest_associations(facts: SqlFacts) -> list[AssociationHint]:
    """Associations candidates déduites des ``join_facts`` de ``facts``.

    Pour chaque paire ``gauche = droite`` d'une condition ``ON`` : on résout
    les tables via les alias, puis on tranche le sens si une seule colonne est
    une FK évidente face à une PK. Dédupliqué, ordre d'apparition préservé."""
    hints: list[AssociationHint] = []
    seen: set[tuple[str, str, str, str]] = set()

    for jf in facts.join_facts:
        for left, right in jf.columns:
            lt, lc = _resolve(left, facts.aliases)
            rt, rc = _resolve(right, facts.aliases)
            # Les deux côtés doivent se rattacher à des tables distinctes.
            if not (lt and rt) or lt == rt:
                continue

            # Sens : le côté FK (*_ID) face au côté PK (ID nu).
            left_fk = _is_fk(lc) and _is_pk(rc)
            right_fk = _is_fk(rc) and _is_pk(lc)
            if right_fk and not left_fk:
                owning, inverse, fk, ref, directed = rt, lt, rc, lc, True
            elif left_fk and not right_fk:
                owning, inverse, fk, ref, directed = lt, rt, lc, rc, True
            else:
                # Sens indéterminé : on normalise l'ordre des tables pour dédup.
                if lt <= rt:
                    owning, inverse, fk, ref = lt, rt, lc, rc
                else:
                    owning, inverse, fk, ref = rt, lt, rc, lc
                directed = False

            key = (owning, inverse, fk, ref)
            if key in seen:
                continue
            seen.add(key)
            hints.append(AssociationHint(owning, inverse, fk, ref, directed))

    return hints
