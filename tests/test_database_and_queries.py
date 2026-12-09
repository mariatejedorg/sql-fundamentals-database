"""Tests del esquema y de las cuatro consultas SQL, sobre una base de datos diminuta
construida en una carpeta temporal cuyos resultados se pueden calcular a mano."""

import sqlite3

import pandas as pd
import pytest

import build_db
import dashboard
import queries

# Cinco empresas en tres sectores. Casos límite incluidos a propósito:
#  - BBB tiene PER negativo (pérdidas) y CCC no tiene PER: no son comparables.
#  - DDD y EEE empatan en margen dentro de Energía.
#  - EEE no tiene precios: no puede aparecer en la consulta que cruza con precios.
EMPRESAS = pd.DataFrame(
    [
        ("AAA", "Alfa", "Banca", 100e9, 10.0, 0.20, 0.05),
        ("BBB", "Beta", "Banca", 50e9, -4.0, 0.10, 0.02),
        ("CCC", "Gamma", "Tecnología", 300e9, None, 0.30, 0.15),
        ("DDD", "Delta", "Energía", 80e9, 8.0, 0.12, 0.01),
        ("EEE", "Épsilon", "Energía", 20e9, 12.0, 0.12, 0.03),
    ],
    columns=["ticker", "nombre", "sector", "market_cap", "per", "margen_beneficio", "crecimiento_ingresos"],
)

# Las fechas se insertan desordenadas: la consulta debe usar la primera y la última por fecha.
PRECIOS = pd.DataFrame(
    [
        ("AAA", "2024-03-01", 110.0),
        ("AAA", "2024-01-01", 100.0),
        ("AAA", "2024-02-01", 500.0),
        ("BBB", "2024-01-01", 50.0),
        ("BBB", "2024-03-01", 40.0),
        ("CCC", "2024-01-01", 200.0),
        ("CCC", "2024-03-01", 250.0),
        ("DDD", "2024-01-01", 10.0),
        ("DDD", "2024-03-01", 10.0),
    ],
    columns=["ticker", "fecha", "precio_cierre"],
)


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    """Base de datos de prueba: se redirige DB_PATH para no tocar db/fundamentales.db."""
    monkeypatch.setattr(build_db, "DB_PATH", tmp_path / "test.db")
    return build_db.build_database(EMPRESAS, PRECIOS)


@pytest.fixture
def conn(db_path):
    connection = build_db.connect(db_path)
    yield connection
    connection.close()


def _run(conn, filename: str) -> pd.DataFrame:
    return queries.run_query(conn, filename)[1]


# ------------------------------------------------------------------ esquema
def test_database_holds_every_row_of_both_tables(conn):
    assert conn.execute("SELECT COUNT(*) FROM empresas").fetchone()[0] == 5
    assert conn.execute("SELECT COUNT(*) FROM precios_historicos").fetchone()[0] == 9


def test_rebuilding_replaces_the_database_instead_of_duplicating_rows(db_path):
    build_db.build_database(EMPRESAS, PRECIOS)  # segunda construcción sobre el mismo fichero

    connection = sqlite3.connect(db_path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM empresas").fetchone()[0] == 5
    finally:
        connection.close()


def test_the_primary_key_rejects_a_duplicated_ticker(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO empresas (ticker, nombre, sector) VALUES ('AAA', 'Otra', 'Banca')")


def test_a_ticker_cannot_have_two_prices_on_the_same_date(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO precios_historicos VALUES ('AAA', '2024-01-01', 1.0)")


def test_name_and_sector_are_mandatory(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO empresas (ticker, nombre) VALUES ('ZZZ', 'Sin sector')")


def test_a_price_for_an_unknown_ticker_is_rejected(conn):
    """H3: las conexiones del proyecto activan PRAGMA foreign_keys."""
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO precios_historicos VALUES ('NO_EXISTE', '2024-01-01', 1.0)")


def test_the_built_database_has_no_orphan_rows_and_enforces_foreign_keys(db_path):
    with build_db.connect(db_path) as connection:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_building_with_a_price_for_an_unknown_company_fails(db_path):
    orphan = pd.concat([PRECIOS, pd.DataFrame([{**PRECIOS.iloc[0].to_dict(), "ticker": "NO_EXISTE"}])], ignore_index=True)

    # pandas envuelve el IntegrityError de SQLite en su propio DatabaseError.
    with pytest.raises((sqlite3.IntegrityError, pd.errors.DatabaseError)) as error:
        build_db.build_database(EMPRESAS, orphan)

    assert "FOREIGN KEY constraint failed" in f"{error.value} {error.value.__cause__}"


def test_queries_open_their_connection_with_foreign_keys_on(db_path, monkeypatch):
    seen = []
    real_run_query = queries.run_query
    monkeypatch.setattr(queries, "run_query", lambda c, f: (seen.append(c.execute("PRAGMA foreign_keys").fetchone()[0]), real_run_query(c, f))[1])

    queries.run_all_queries(db_path)

    assert seen and set(seen) == {1}


# --------------------------------------------------- 01: ranking de PER
def test_per_ranking_drops_missing_and_negative_per_and_sorts_within_sector(conn):
    result = _run(conn, "01_ranking_per_por_sector.sql")

    # Fuera BBB (PER negativo) y CCC (sin PER). Dentro de Energía, el PER más bajo primero.
    assert result["ticker"].tolist() == ["AAA", "DDD", "EEE"]
    assert result["per"].tolist() == [10.0, 8.0, 12.0]
    assert result["sector"].tolist() == ["Banca", "Energía", "Energía"]


# ------------------------------------------------- 02: mejor margen
def test_best_margin_returns_the_leader_of_each_sector_and_keeps_ties(conn):
    result = _run(conn, "02_mejor_margen_por_sector.sql")

    leaders = {sector: sorted(group["ticker"]) for sector, group in result.groupby("sector")}
    assert leaders == {"Banca": ["AAA"], "Tecnología": ["CCC"], "Energía": ["DDD", "EEE"]}
    assert result["margen_beneficio"].is_monotonic_decreasing


def test_best_margin_agrees_with_the_same_question_answered_in_pandas(conn):
    result = _run(conn, "02_mejor_margen_por_sector.sql")
    best = EMPRESAS.groupby("sector")["margen_beneficio"].transform("max")
    expected = EMPRESAS[EMPRESAS["margen_beneficio"] == best]

    assert sorted(result["ticker"]) == sorted(expected["ticker"])


# ---------------------------------------------- 03: agregados por sector
def test_sector_aggregates_match_the_hand_computed_values(conn):
    result = _run(conn, "03_evolucion_metrica_por_sector.sql").set_index("sector")

    # Tecnología: 300 bn, una empresa sin PER (la media de ningún valor es nula).
    assert result.loc["Tecnología", "num_empresas"] == 1
    assert result.loc["Tecnología", "cap_total_bn"] == 300.0
    assert pd.isna(result.loc["Tecnología", "per_medio"])
    # Banca: 100 + 50 = 150 bn; PER medio (10 + -4) / 2 = 3; margen medio (20% + 10%) / 2.
    assert result.loc["Banca", "cap_total_bn"] == 150.0
    assert result.loc["Banca", "per_medio"] == 3.0
    assert result.loc["Banca", "margen_medio_pct"] == 15.0
    # Energía: 80 + 20 = 100 bn; PER medio (8 + 12) / 2 = 10.
    assert result.loc["Energía", "num_empresas"] == 2
    assert result.loc["Energía", "per_medio"] == 10.0


def test_sector_aggregates_are_sorted_by_total_market_cap(conn):
    result = _run(conn, "03_evolucion_metrica_por_sector.sql")

    assert result["sector"].tolist() == ["Tecnología", "Banca", "Energía"]
    assert result["num_empresas"].sum() == len(EMPRESAS)  # GROUP BY no pierde ni duplica filas


# ------------------------------------------------ 04: rentabilidad (JOIN)
def test_return_uses_the_first_and_last_date_not_the_insertion_order(conn):
    result = _run(conn, "04_rentabilidad_reciente_por_empresa.sql").set_index("ticker")

    # AAA: 100 -> 110 = +10%. El 500 intermedio, insertado en medio, no debe influir.
    assert result.loc["AAA", "rentabilidad_pct"] == 10.0
    assert result.loc["BBB", "rentabilidad_pct"] == -20.0
    assert result.loc["CCC", "rentabilidad_pct"] == 25.0
    assert result.loc["DDD", "rentabilidad_pct"] == 0.0


def test_a_company_without_prices_is_left_out_by_the_inner_join(conn):
    result = _run(conn, "04_rentabilidad_reciente_por_empresa.sql")

    assert "EEE" not in result["ticker"].tolist()
    assert len(result) == 4
    assert result["rentabilidad_pct"].is_monotonic_decreasing


def test_return_agrees_with_the_same_calculation_in_pandas(conn):
    result = _run(conn, "04_rentabilidad_reciente_por_empresa.sql").set_index("ticker")
    ordered = PRECIOS.sort_values("fecha").groupby("ticker")["precio_cierre"]
    expected = ((ordered.last() / ordered.first() - 1) * 100).round(1)

    assert result["rentabilidad_pct"].to_dict() == expected.to_dict()


# ---------------------------------------------------- ejecución conjunta
def test_every_listed_query_file_exists_and_documents_its_business_objective(db_path):
    results = queries.run_all_queries(db_path)

    assert [r["archivo"] for r in results] == queries.QUERY_FILES
    assert all(r["objetivo"].startswith("Objetivo de negocio:") for r in results)
    assert all(isinstance(r["resultado"], pd.DataFrame) for r in results)


def test_business_objective_is_read_from_the_leading_comment_block_only():
    sql = "-- Objetivo: primera línea\n-- y segunda.\nSELECT 1;\n-- comentario posterior\n"

    assert queries._business_objective(sql) == "Objetivo: primera línea y segunda."
    assert queries._business_objective("SELECT 1;") == ""


def test_the_dashboard_is_built_from_the_query_results(db_path, tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "OUTPUTS_DIR", tmp_path / "out")

    path = dashboard.build_dashboard(queries.run_all_queries(db_path), len(EMPRESAS))

    html = path.read_text(encoding="utf-8")
    assert path.name == "dashboard.html"
    assert html.lstrip().lower().startswith("<!doctype html>")
    assert "Alfa" in html
