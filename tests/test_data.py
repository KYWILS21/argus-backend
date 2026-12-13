"""Analytics module tests, including the SQL sandbox."""
import importlib
import io
import os
import sqlite3
import sys

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from argus_data import DataManager  # noqa: E402

CSV = b"""Date,Service,Revenue,Customer
2026-01-05,Drain Cleaning,"$1,200.00",A
2026-01-12,Water Heater,$2500,B
2026-02-03,Drain Cleaning,$800,C
2026-02-20,Inspection,$150,A
2026-03-01,Water Heater,$3000,D
"""


@pytest.fixture
def dm(tmp_path):
    db = str(tmp_path / "t.db")

    def conn():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c
    m = DataManager(str(tmp_path), conn, "https://argus.test")
    m.ingest("Plumbing Jobs.csv", CSV)
    return m


def test_ingest_cleans_columns_and_types(dm):
    assert dm.list()[0]["name"] == "plumbing_jobs"
    df = dm._load("plumbing_jobs")
    assert list(df.columns) == ["date", "service", "revenue", "customer"]
    assert df["revenue"].sum() == 7650
    assert pd.api.types.is_datetime64_any_dtype(df["date"])


def test_profile(dm):
    p = dm.profile("plumbing_jobs")
    assert "5 rows" in p and "`revenue` | number" in p and "2026-01-05 → 2026-03-01" in p


def test_query(dm):
    out = dm.query("plumbing_jobs", "SELECT service, SUM(revenue) AS rev FROM data GROUP BY 1 ORDER BY 2 DESC")
    assert out.splitlines()[2].startswith("| Water Heater | 5,500.00")


@pytest.mark.parametrize("sql", [
    "DROP TABLE data",
    "SELECT 1; SELECT 2",
    "SELECT * FROM read_csv('/etc/passwd')",
    "SELECT * FROM read_text('/etc/hostname')",
    "WITH x AS (SELECT 1) SELECT * FROM read_csv_auto('/etc/passwd')",
    "COPY data TO '/tmp/out.csv'",
])
def test_sandbox_blocks(dm, sql):
    assert dm.query("plumbing_jobs", sql).startswith("Query failed")


def test_result_cap(tmp_path, dm):
    big = ("n\n" + "\n".join(str(i) for i in range(1000))).encode()
    dm.ingest("big.csv", big)
    assert "first 200 rows" in dm.query("big", "SELECT * FROM data")


def test_chart(dm):
    out = dm.chart("plumbing_jobs", "SELECT service, SUM(revenue) AS rev FROM data GROUP BY 1", title="Revenue")
    fname = out.split("/charts/")[1].split(")")[0]
    assert dm.chart_path(fname) and os.path.getsize(dm.chart_path(fname)) > 1000
    assert dm.chart_path("../../t.db") is None


def test_bad_upload(dm):
    with pytest.raises(ValueError):
        dm.ingest("notes.txt", b"hi")


def test_unknown_dataset(dm):
    with pytest.raises(KeyError):
        dm.profile("nope")


def test_api(tmp_path, monkeypatch):
    monkeypatch.setenv("ARGUS_BEARER_TOKEN", "t")
    monkeypatch.setenv("ARGUS_DB_PATH", str(tmp_path / "app.db"))
    import main
    importlib.reload(main)
    main.data_manager = DataManager(str(tmp_path), main.get_db_connection, "https://argus.test")
    from fastapi.testclient import TestClient
    c = TestClient(main.app)
    h = {"Authorization": "Bearer t"}
    files = {"file": ("jobs.csv", io.BytesIO(CSV), "text/csv")}
    assert c.post("/api/data/upload", files=files).status_code == 403
    files = {"file": ("jobs.csv", io.BytesIO(CSV), "text/csv")}
    r = c.post("/api/data/upload", files=files, headers=h)
    assert r.status_code == 200 and r.json()["dataset"]["rows"] == 5
    assert c.get("/api/data", headers=h).json()["datasets"][0]["name"] == "jobs"
    out = main.execute_jarvis_tool_call("chart_dataset", {"dataset": "jobs", "sql": "SELECT service, revenue FROM data"})
    fname = out.split("/charts/")[1].split(")")[0]
    assert c.get(f"/charts/{fname}").headers["content-type"] == "image/png"
    assert c.delete("/api/data/jobs", headers=h).status_code == 200
    assert c.get("/api/data", headers=h).json()["datasets"] == []
