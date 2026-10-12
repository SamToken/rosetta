"""
Inférence d'associations Doctrine (#7 incrément 2).

suggest_associations déduit des associations candidates à partir des jointures
structurées de parse_sql. Heuristique conservatrice : sens tranché seulement
quand une FK (*_ID) fait face à une PK (ID nue). Tables 100 % fictives.
"""

from analyzers.sql_analyzer import parse_sql
from analyzers.doctrine_hints import suggest_associations, AssociationHint
from generators.sql_map_generator import SqlMapGenerator
from ir.schema import create_ir, EntryPoint, Operation, OperationType


def test_sens_tranche_fk_vers_pk():
    f = parse_sql("SELECT x FROM T_ALPHA a JOIN T_BETA b ON a.id = b.alpha_id")
    hints = suggest_associations(f)
    assert len(hints) == 1
    h = hints[0]
    # b.alpha_id est la FK → T_BETA ManyToOne T_ALPHA
    assert h.owning_table == "T_BETA"
    assert h.inverse_table == "T_ALPHA"
    assert h.fk_column == "alpha_id"
    assert h.directed is True
    assert h.kind == "@ManyToOne"


def test_sens_tranche_ordre_inverse():
    # FK à gauche, PK à droite → même conclusion.
    f = parse_sql("SELECT x FROM T_BETA b JOIN T_ALPHA a ON b.alpha_id = a.id")
    hints = suggest_associations(f)
    assert len(hints) == 1
    assert hints[0].owning_table == "T_BETA"
    assert hints[0].inverse_table == "T_ALPHA"
    assert hints[0].directed is True


def test_sens_indetermine():
    # Deux colonnes non-FK évidentes → association sans direction.
    f = parse_sql("SELECT x FROM T_ALPHA a JOIN T_BETA b ON a.code = b.code")
    hints = suggest_associations(f)
    assert len(hints) == 1
    assert hints[0].directed is False
    # Tables normalisées dans l'ordre pour la dédup.
    assert hints[0].owning_table == "T_ALPHA"
    assert hints[0].inverse_table == "T_BETA"


def test_colonne_non_qualifiee_ignoree():
    # Sans alias/table résoluble des deux côtés, pas de suggestion.
    f = parse_sql("SELECT x FROM T_ALPHA a JOIN T_BETA b ON id = alpha_id")
    assert suggest_associations(f) == []


def test_dedup_sur_plusieurs_operations():
    f = parse_sql(
        "SELECT x FROM T_ALPHA a "
        "JOIN T_BETA b ON a.id = b.alpha_id "
        "JOIN T_GAMMA g ON a.id = g.alpha_id"
    )
    hints = suggest_associations(f)
    assert len(hints) == 2
    assert {h.owning_table for h in hints} == {"T_BETA", "T_GAMMA"}


def _fake_kb(mapping):
    """Lookup KB fictif : token → (label, confiance). Format to_enricher_dict."""
    def _lookup(tok):
        hit = mapping.get(tok.upper())
        if not hit:
            return {"found": False, "label": None, "confiance": None}
        return {"found": True, "label": hit[0], "confiance": hit[1]}
    return _lookup


def test_annotation_kb_tables_et_colonnes():
    ir = create_ir(source_file="/x/AlphaService.php", controller_name="Alpha")
    ir.entry_points = [EntryPoint(name="getX", original_name="getX",
                                  start_line=1, end_line=50)]
    ir.operations = [
        Operation(id="op1", type=OperationType.DB_READ,
                  details="SELECT a.c_typ_flx FROM T_ALPHA a WHERE a.statut = 'X'",
                  source_line=10),
    ]
    kb = _fake_kb({
        "T_ALPHA": ("Table des flux interco", "high"),
        "C_TYP_FLX": ("Type de Flux", "medium"),
    })
    out = SqlMapGenerator().generate([ir], kb_lookup=kb)
    assert "**Sémantique KB** :" in out
    assert "`T_ALPHA` : Table des flux interco _(KB high)_" in out
    # Colonne qualifiée a.c_typ_flx → lookup sur le nom nu C_TYP_FLX.
    assert "`c_typ_flx` : Type de Flux _(KB medium)_" in out


def test_sans_kb_pas_de_section_semantique():
    ir = create_ir(source_file="/x/AlphaService.php", controller_name="Alpha")
    ir.entry_points = [EntryPoint(name="getX", original_name="getX",
                                  start_line=1, end_line=50)]
    ir.operations = [
        Operation(id="op1", type=OperationType.DB_READ,
                  details="SELECT a.x FROM T_ALPHA a", source_line=10),
    ]
    out = SqlMapGenerator().generate([ir])  # pas de kb_lookup
    assert "Sémantique KB" not in out


def test_rendu_associations_dans_la_carte():
    ir = create_ir(source_file="/x/AlphaService.php", controller_name="Alpha")
    ir.entry_points = [EntryPoint(name="getX", original_name="getX",
                                  start_line=1, end_line=50)]
    ir.operations = [
        Operation(id="op1", type=OperationType.DB_READ,
                  details="SELECT a.x FROM T_ALPHA a JOIN T_BETA b ON a.id = b.alpha_id",
                  source_line=10),
    ]
    out = SqlMapGenerator().generate([ir])
    assert "Associations Doctrine (suggestions)" in out
    assert "`T_BETA` ⟶ `T_ALPHA`" in out
    assert "@ManyToOne" in out
