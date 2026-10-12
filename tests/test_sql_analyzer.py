"""
Extracteur structurel SQL (#7 incrément 1).

parse_sql transforme une chaîne SQL en faits (tables, jointures, colonnes,
drapeaux). Best-effort regex, sans dépendance ni base. Tables 100 % fictives.
"""

from analyzers.sql_analyzer import parse_sql, _split_table_alias, _eq_pairs
from generators.sql_map_generator import SqlMapGenerator
from ir.schema import create_ir, EntryPoint, Operation, OperationType


def test_select_join():
    f = parse_sql("SELECT a.x, b.y FROM T_ALPHA a JOIN T_BETA b ON a.id = b.a_id WHERE a.statut = 'X'")
    assert "T_ALPHA" in f.tables_read
    assert "T_BETA" in f.tables_read
    assert any("T_BETA ON" in j for j in f.joins)
    assert "a.statut" in f.where_columns


def test_ecritures():
    assert parse_sql("INSERT INTO T_GAMMA (x) VALUES (1)").tables_written == ["T_GAMMA"]
    assert parse_sql("UPDATE T_DELTA SET x = 1").tables_written == ["T_DELTA"]
    assert parse_sql("DELETE FROM T_EPS WHERE id = 1").tables_written == ["T_EPS"]


def test_select_star():
    assert parse_sql("SELECT * FROM T_ALPHA").select_star is True


def test_oracle_outer_join():
    f = parse_sql("SELECT x FROM T_A a, T_B b WHERE a.id = b.id(+)")
    assert f.oracle_outer_join is True
    assert "T_A" in f.tables_read and "T_B" in f.tables_read  # FROM séparé par virgule


def test_subquery():
    assert parse_sql("SELECT x FROM T_A WHERE id IN (SELECT id FROM T_B)").subquery is True


def test_non_sql_vide():
    assert parse_sql("bonjour le monde").is_empty is True
    assert parse_sql("").is_empty is True


def test_generateur_sql_map():
    ir = create_ir(source_file="/x/AlphaService.php", controller_name="Alpha")
    ir.entry_points = [EntryPoint(name="getX", original_name="getX",
                                  start_line=1, end_line=50)]
    ir.operations = [
        Operation(id="op1", type=OperationType.DB_READ,
                  details="SELECT * FROM T_ALPHA a JOIN T_BETA b ON a.id = b.a_id",
                  source_line=10),
        Operation(id="op2", type=OperationType.DB_WRITE,
                  details="INSERT INTO T_GAMMA", source_line=20),
    ]
    out = SqlMapGenerator().generate([ir])
    assert "## AlphaService" in out
    assert "T_ALPHA" in out and "T_GAMMA" in out
    assert "getX()" in out
    assert "SELECT *" in out


def test_generateur_vide():
    ir = create_ir(source_file="/x/Empty.php", controller_name="Empty")
    assert "Aucune opération SQL" in SqlMapGenerator().generate([ir])


# --- Incrément 2 : socle lignée / associations (join_facts + aliases) ---------

def test_split_table_alias():
    assert _split_table_alias("T_ALPHA a") == ("T_ALPHA", "a")
    assert _split_table_alias("T_ALPHA AS a") == ("T_ALPHA", "a")
    assert _split_table_alias("T_ALPHA") == ("T_ALPHA", "")
    assert _split_table_alias("") == ("", "")


def test_eq_pairs_garde_colonnes_ignore_litteraux():
    # Seules les égalités colonne=colonne sont retenues.
    pairs = _eq_pairs("a.id = b.a_id AND a.statut = 'X' AND a.n = 42")
    assert pairs == [("a.id", "b.a_id")]


def test_eq_pairs_dedup_et_ordre():
    pairs = _eq_pairs("a.id = b.a_id AND b.a_id = a.id AND a.id = b.a_id")
    # Dédup sur la paire exacte, ordre d'apparition préservé.
    assert pairs == [("a.id", "b.a_id"), ("b.a_id", "a.id")]


def test_parse_sql_join_facts_et_aliases():
    f = parse_sql(
        "SELECT a.x, b.y FROM T_ALPHA a "
        "JOIN T_BETA AS b ON a.id = b.alpha_id "
        "JOIN T_GAMMA g ON b.id = g.beta_id AND g.actif = 'O'"
    )
    # Alias résolus (alias → TABLE, et TABLE → TABLE).
    assert f.aliases["A"] == "T_ALPHA"
    assert f.aliases["B"] == "T_BETA"
    assert f.aliases["G"] == "T_GAMMA"
    assert f.aliases["T_ALPHA"] == "T_ALPHA"
    # Deux jointures structurées, chacune avec ses paires de colonnes.
    assert [jf.table for jf in f.join_facts] == ["T_BETA", "T_GAMMA"]
    assert f.join_facts[0].columns == [("a.id", "b.alpha_id")]
    # La 2e jointure : seule la paire colonne=colonne, pas le littéral 'O'.
    assert f.join_facts[1].columns == [("b.id", "g.beta_id")]


def test_generateur_colonnes_par_methode():
    ir = create_ir(source_file="/x/AlphaService.php", controller_name="Alpha")
    ir.entry_points = [EntryPoint(name="getX", original_name="getX",
                                  start_line=1, end_line=50)]
    ir.operations = [
        Operation(id="op1", type=OperationType.DB_READ,
                  details="SELECT a.nom, a.code FROM T_ALPHA a WHERE a.statut = 'X'",
                  source_line=10),
    ]
    out = SqlMapGenerator().generate([ir])
    assert "colonnes :" in out
    assert "`a.nom`" in out and "`a.code`" in out and "`a.statut`" in out
