"""Tests remontée des fiches kb_type=bug — KB temporaire, données 100 % fictives.

Régression du bloquant démo : un bug ancré sur un fichier voisin du même
domaine (le Controller) ne remontait pas à l'analyse du Service, parce que
`bug_entries_for` ne scorait que sur le nom de fichier, jamais sur le domaine.
"""

import tempfile
from pathlib import Path

import pytest


def _write_bug_fiche(dir_: Path, nom: str, fichier: str, domaine: str) -> None:
    (dir_ / f"bug_{nom}.md").write_text(
        "---\n"
        "kb_type: bug\n"
        f"kb_nom: {nom}\n"
        f"kb_fichier: {fichier}\n"
        f"kb_domaine: {domaine}\n"
        "kb_confiance: high\n"
        "---\n"
        "## Label\n"
        "Bug fictif de test\n"
        "## Sémantique\n"
        "Variable fictive Wibbled accédée comme tableau alors qu'elle vaut false.\n",
        encoding="utf-8",
    )


def test_bug_ancré_sur_controller_remonte_au_service_du_domaine():
    pytest.importorskip("frontmatter")
    from analyzers.kb_context import KBContextProvider

    fiches = Path(tempfile.mkdtemp()) / "kb"
    fiches.mkdir()
    # Bug documenté sur le Controller, mais domaine = le Service.
    _write_bug_fiche(
        fiches,
        nom="FALSE_INDEX_WIBBLED",
        fichier="acme/application/src/Controller/AcmeWidgetExecutionController.php",
        domaine="AcmeWidgetService",
    )
    prov = KBContextProvider(fiches, verbose=False)

    # Sans domaine, le stem du Service matche le domaine de la fiche → remonte.
    bugs = prov.bug_entries_for("AcmeWidgetService.php")
    assert [b.nom for b in bugs] == ["FALSE_INDEX_WIBBLED"]

    # Avec domaine explicite identique → remonte aussi.
    bugs = prov.bug_entries_for("Autre.php", domain="AcmeWidgetService")
    assert [b.nom for b in bugs] == ["FALSE_INDEX_WIBBLED"]


def test_bug_hors_domaine_ne_remonte_pas():
    pytest.importorskip("frontmatter")
    from analyzers.kb_context import KBContextProvider

    fiches = Path(tempfile.mkdtemp()) / "kb"
    fiches.mkdir()
    _write_bug_fiche(
        fiches,
        nom="FALSE_INDEX_WIBBLED",
        fichier="acme/application/src/Controller/AcmeWidgetExecutionController.php",
        domaine="AcmeWidgetService",
    )
    prov = KBContextProvider(fiches, verbose=False)

    # Fichier et domaine sans rapport → aucun bruit.
    assert prov.bug_entries_for("FooBarBaz.php", domain="QuuxService") == []


def test_bug_matche_toujours_par_nom_de_fichier():
    pytest.importorskip("frontmatter")
    from analyzers.kb_context import KBContextProvider

    fiches = Path(tempfile.mkdtemp()) / "kb"
    fiches.mkdir()
    # Le kb_fichier contient le stem du fichier analysé (ancien comportement).
    _write_bug_fiche(
        fiches,
        nom="NULL_DEREF_QUUX",
        fichier="acme/application/src/Service/QuuxService.php",
        domaine="AutreDomaine",
    )
    prov = KBContextProvider(fiches, verbose=False)

    bugs = prov.bug_entries_for("QuuxService.php")
    assert [b.nom for b in bugs] == ["NULL_DEREF_QUUX"]
