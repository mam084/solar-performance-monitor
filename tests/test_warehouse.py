"""The warehouse frames must match the Snowflake DDL column for column."""

import re
from pathlib import Path

import pytest

from solarmon import config
from solarmon.warehouse import mart_frames, site_frames

SQL_DIR = Path(__file__).resolve().parents[1] / "warehouse"


def ddl_columns() -> dict[str, list[str]]:
    """{'MARTS.EVENTS': ['EVENT_ID', ...]} parsed from every CREATE TABLE in warehouse/*.sql."""
    out = {}
    for f in sorted(SQL_DIR.glob("*.sql")):
        sql = f.read_text()
        for m in re.finditer(r"CREATE TABLE IF NOT EXISTS SOLARMON\.(\w+\.\w+) \((.*?)\n\)", sql, re.S):
            cols = []
            for line in m.group(2).splitlines():
                line = re.sub(r"--.*", "", line).strip()
                word = line.split(" ", 1)[0] if line else ""
                if word and word.isupper() and word not in ("PRIMARY",):
                    cols.append(word)
            out[m.group(1)] = cols
    return out


@pytest.fixture(scope="module")
def processed(tmp_path_factory):
    root = tmp_path_factory.mktemp("data")
    old = config.DATA_DIR
    config.DATA_DIR = root
    try:
        from solarmon.pipeline import build
        build(2107, demo=True, verbose=False)
    finally:
        config.DATA_DIR = old
    return root / "processed" / "2107"


def test_every_frame_matches_its_table(processed):
    ddl = ddl_columns()
    defaults = {"LOADED_AT", "UPDATED_AT"}  # filled by Snowflake
    frames = {**site_frames(), **mart_frames(processed)}
    for table, df in frames.items():
        assert table in ddl, f"{table} has no CREATE TABLE"
        assert list(df.columns) == [c for c in ddl[table] if c not in defaults], table


def test_decisions_table_is_never_loaded(processed):
    assert "MARTS.TICKET_DECISIONS" not in mart_frames(processed)


def test_marts_content(processed):
    f = mart_frames(processed)
    assert f["MARTS.DAILY_PERFORMANCE"]["DAY"].is_unique
    assert f["MARTS.EVENTS"]["EVENT_ID"].is_unique and len(f["MARTS.EVENTS"]) == 7
    assert set(f["MARTS.TICKETS"]["EVENT_ID"]) == set(f["MARTS.EVENTS"]["EVENT_ID"])
    assert f["MARTS.PIPELINE_RUNS"]["RUN_ID"].iloc[0] == f["MARTS.EVENTS"]["RUN_ID"].iloc[0]


def test_site_config_tables():
    f = site_frames()
    assert len(f["RAW.SITES"]) == 5
    m = f["RAW.SIGNAL_MAP"]
    assert m.loc[(m.SYSTEM_ID == 2107) & (m.SIGNAL == "ambient_temp"), "UNIT"].iloc[0] == "F"
    c = f["RAW.FILE_CLOCKS"]
    assert c.loc[c.SYSTEM_ID == 2107, "IS_UTC"].all()


# --------------------------------------------------------------------------- live load
# Runs the DDL and `push` against fakesnow, a local Snowflake emulator (DuckDB underneath).
# It doesn't model warehouses, roles or grants, so those account-admin statements are
# skipped; every schema, table, view and the load itself are the real code path.
ADMIN = ("GRANT", "CREATE ROLE", "CREATE WAREHOUSE")

@pytest.fixture
def snowflake(processed, monkeypatch):
    fakesnow = pytest.importorskip("fakesnow")
    pytest.importorskip("snowflake.connector")
    monkeypatch.setattr(config, "DATA_DIR", processed.parent.parent)
    for k in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD"):
        monkeypatch.setenv(k, "test")
    with fakesnow.patch(create_database_on_connect=True, create_schema_on_connect=True):
        import snowflake.connector
        conn = snowflake.connector.connect(account="test", user="test", password="test", database="SOLARMON")
        for f in sorted(SQL_DIR.glob("*.sql")):
            sql = re.sub(r"--[^\n]*", "", f.read_text())
            for stmt in (s.strip() for s in sql.split(";")):
                if stmt and not stmt.upper().startswith(ADMIN):
                    conn.cursor().execute(stmt)
        yield conn.cursor()
        conn.close()


def _counts(cur) -> dict[str, int]:
    tables = ["RAW.SITES", "MARTS.INTERVAL_PERFORMANCE", "MARTS.DAILY_PERFORMANCE", "MARTS.EVENTS",
              "MARTS.TICKETS", "MARTS.PIPELINE_RUNS"]
    return {t: cur.execute(f"SELECT COUNT(*) FROM SOLARMON.{t}").fetchone()[0] for t in tables}


def test_push_loads_every_table_and_reruns_without_duplicates(snowflake, processed):
    from solarmon import warehouse
    frames = {**site_frames(), **mart_frames(processed)}
    warehouse.push([2107])
    first = _counts(snowflake)
    assert first == {t: len(frames[t]) for t in first}
    warehouse.push([2107])
    assert _counts(snowflake) == first
    # VARIANT columns arrive parsed, not as strings
    kind = snowflake.execute("SELECT EVIDENCE:reason::VARCHAR FROM SOLARMON.MARTS.EVENTS "
                             "WHERE EVIDENCE:reason IS NOT NULL LIMIT 1").fetchone()
    assert kind and kind[0]


def test_ticket_queue_keeps_the_drafts_status(snowflake, processed):
    from solarmon import warehouse
    warehouse.push([2107])
    got = dict(snowflake.execute("SELECT TICKET_ID, STATUS FROM SOLARMON.MARTS.TICKET_QUEUE").fetchall())
    want = {t["TICKET_ID"]: t["DRAFT_STATUS"] for t in mart_frames(processed)["MARTS.TICKETS"].to_dict("records")}
    assert got == want


def test_a_failed_push_leaves_the_previous_load_intact(snowflake, monkeypatch):
    from solarmon import warehouse
    warehouse.push([2107])
    before = _counts(snowflake)
    real = warehouse.replace_rows

    def failing(cur, table, *a, **kw):
        if table == "MARTS.TICKETS":  # after INTERVAL_PERFORMANCE, DAILY_PERFORMANCE and EVENTS were replaced
            raise RuntimeError("connection dropped")
        return real(cur, table, *a, **kw)

    monkeypatch.setattr(warehouse, "replace_rows", failing)
    with pytest.raises(RuntimeError):
        warehouse.push([2107])
    assert _counts(snowflake) == before
