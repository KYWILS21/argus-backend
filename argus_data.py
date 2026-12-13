"""
ARGUS data analytics module.

Upload a CSV or Excel file, then ask questions about it. The model answers by
writing read-only DuckDB SQL, which runs in a locked-down connection:
- the dataset is loaded into memory first, then file and network access is
  switched off and the setting is locked, so SQL can't read other files on the
  server or write anything;
- queries are cut off after a few seconds and results are capped.

Charts are rendered with matplotlib to PNGs with random, unguessable names.
"""

import io
import os
import re
import sqlite3
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

import duckdb
import pandas as pd

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import matplotlib.ticker  # noqa: E402

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_RESULT_ROWS = 200
QUERY_TIMEOUT_S = 8.0
TABLE = "data"  # every dataset is queried as `data`


def clean_name(name: str) -> str:
    base = os.path.splitext(os.path.basename(name or ""))[0]
    return re.sub(r"[^a-z0-9_]+", "_", base.lower()).strip("_")[:48] or f"dataset_{int(time.time())}"


class DataManager:
    def __init__(self, workspace_dir: str, get_conn: Callable[[], sqlite3.Connection], public_base_url: str = ""):
        self.data_dir = os.path.join(workspace_dir, "datasets")
        self.chart_dir = os.path.join(workspace_dir, "charts")
        os.makedirs(self.data_dir, exist_ok=True)
        os.makedirs(self.chart_dir, exist_ok=True)
        self.get_conn = get_conn
        self.public_base_url = public_base_url.rstrip("/")
        conn = get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS datasets (
                name TEXT PRIMARY KEY, path TEXT, rows INTEGER, columns INTEGER,
                original_filename TEXT, created_at REAL
            )
        """)
        conn.commit()
        conn.close()

    # ------------------------------------------------------------------ load
    def ingest(self, filename: str, content: bytes, name: str = "") -> Dict[str, Any]:
        if len(content) > MAX_UPLOAD_BYTES:
            raise ValueError("File is over 25 MB.")
        ext = os.path.splitext(filename.lower())[1]
        if ext == ".csv":
            df = pd.read_csv(io.BytesIO(content))
        elif ext in (".xlsx", ".xls"):
            df = pd.read_excel(io.BytesIO(content))
        else:
            raise ValueError("Upload a .csv or .xlsx file.")
        df = self._tidy(df)
        name = clean_name(name or filename)
        path = os.path.join(self.data_dir, f"{name}.pkl")
        df.to_pickle(path)
        conn = self.get_conn()
        conn.execute("INSERT OR REPLACE INTO datasets VALUES (?, ?, ?, ?, ?, ?)",
                     (name, path, len(df), len(df.columns), filename, time.time()))
        conn.commit()
        conn.close()
        return {"name": name, "rows": len(df), "columns": list(df.columns)}

    @staticmethod
    def _tidy(df: pd.DataFrame) -> pd.DataFrame:
        cols, seen = [], {}
        for c in df.columns:
            c2 = re.sub(r"[^a-z0-9_]+", "_", str(c).strip().lower()).strip("_") or "col"
            seen[c2] = seen.get(c2, 0) + 1
            cols.append(c2 if seen[c2] == 1 else f"{c2}_{seen[c2]}")
        df.columns = cols
        for c in df.columns:
            if df[c].dtype == object or pd.api.types.is_string_dtype(df[c]):
                s = df[c].astype(str).str.strip()
                money = s.str.replace(r"[$,]", "", regex=True)
                num = pd.to_numeric(money, errors="coerce")
                if num.notna().mean() > 0.9 and df[c].notna().any():
                    df[c] = num
                    continue
                if re.search(r"date|time|day|month", c):
                    dt = pd.to_datetime(df[c], errors="coerce")
                    if dt.notna().mean() > 0.9:
                        df[c] = dt
        return df

    def list(self) -> List[Dict[str, Any]]:
        conn = self.get_conn()
        rows = [dict(r) for r in conn.execute(
            "SELECT name, rows, columns, original_filename, created_at FROM datasets ORDER BY created_at DESC")]
        conn.close()
        return rows

    def _load(self, name: str) -> pd.DataFrame:
        conn = self.get_conn()
        row = conn.execute("SELECT path FROM datasets WHERE name = ?", (clean_name(name),)).fetchone()
        conn.close()
        if not row or not os.path.exists(row["path"]):
            raise KeyError(f"No dataset named `{clean_name(name)}`. Upload it first.")
        return pd.read_pickle(row["path"])

    def delete(self, name: str) -> bool:
        conn = self.get_conn()
        row = conn.execute("SELECT path FROM datasets WHERE name = ?", (clean_name(name),)).fetchone()
        if row:
            conn.execute("DELETE FROM datasets WHERE name = ?", (clean_name(name),))
            conn.commit()
            if os.path.exists(row["path"]):
                os.remove(row["path"])
        conn.close()
        return bool(row)

    # ------------------------------------------------------------------ profile
    def profile(self, name: str) -> str:
        df = self._load(name)
        out = [f"### Dataset `{clean_name(name)}`: {len(df):,} rows × {len(df.columns)} columns",
               f"Query it as table `{TABLE}`.", "", "| column | type | missing | summary |", "|---|---|---|---|"]
        for c in df.columns:
            s = df[c]
            miss = f"{s.isna().mean():.0%}"
            if pd.api.types.is_numeric_dtype(s):
                summ = f"min {s.min():,.2f} · mean {s.mean():,.2f} · max {s.max():,.2f}" if s.notna().any() else "empty"
                t = "number"
            elif pd.api.types.is_datetime64_any_dtype(s):
                summ = f"{s.min():%Y-%m-%d} → {s.max():%Y-%m-%d}" if s.notna().any() else "empty"
                t = "date"
            else:
                top = s.astype(str).value_counts().head(3)
                summ = f"{s.nunique():,} distinct; top: " + ", ".join(f"{k} ({v})" for k, v in top.items())
                t = "text"
            out.append(f"| `{c}` | {t} | {miss} | {summ[:120]} |")
        return "\n".join(out)

    # ------------------------------------------------------------------ query
    @staticmethod
    def _check_sql(sql: str) -> str:
        sql = (sql or "").strip().rstrip(";").strip()
        if not sql:
            raise ValueError("Empty query.")
        if ";" in sql:
            raise ValueError("Only one statement is allowed.")
        if not re.match(r"^(select|with)\b", sql, re.I):
            raise ValueError("Only SELECT queries are allowed.")
        return sql

    def query_df(self, name: str, sql: str) -> pd.DataFrame:
        sql = self._check_sql(sql)
        df = self._load(name)
        con = duckdb.connect(":memory:")
        try:
            con.register(TABLE, df)
            con.execute("SET enable_external_access = false")
            con.execute("SET lock_configuration = true")
            timer = threading.Timer(QUERY_TIMEOUT_S, con.interrupt)
            timer.start()
            try:
                return con.execute(f"SELECT * FROM ({sql}) AS q LIMIT {MAX_RESULT_ROWS + 1}").df()
            finally:
                timer.cancel()
        finally:
            con.close()

    def query(self, name: str, sql: str) -> str:
        try:
            res = self.query_df(name, sql)
        except Exception as e:
            return f"Query failed: {e}"
        note = ""
        if len(res) > MAX_RESULT_ROWS:
            res = res.head(MAX_RESULT_ROWS)
            note = f"\n\n(Showing the first {MAX_RESULT_ROWS} rows.)"
        if res.empty:
            return "The query returned no rows."
        return self._md_table(res.head(50)) + (
            f"\n\n({len(res)} rows; first 50 shown.)" if len(res) > 50 else "") + note

    @staticmethod
    def _md_table(df: pd.DataFrame) -> str:
        def fmt(v):
            if isinstance(v, float):
                return f"{v:,.2f}"
            if isinstance(v, pd.Timestamp):
                return f"{v:%Y-%m-%d}"
            return str(v).replace("|", "/")
        head = "| " + " | ".join(map(str, df.columns)) + " |"
        sep = "|" + "---|" * len(df.columns)
        rows = ["| " + " | ".join(fmt(v) for v in r) + " |" for r in df.itertuples(index=False)]
        return "\n".join([head, sep] + rows)

    # ------------------------------------------------------------------ chart
    def chart(self, name: str, sql: str, kind: str = "bar", x: str = "", y: str = "", title: str = "") -> str:
        try:
            res = self.query_df(name, sql).head(MAX_RESULT_ROWS)
        except Exception as e:
            return f"Query failed: {e}"
        if res.empty or len(res.columns) < 2:
            return "A chart needs a query that returns at least two columns."
        x = x if x in res.columns else res.columns[0]
        ys = [y] if y in res.columns else [c for c in res.columns if c != x and pd.api.types.is_numeric_dtype(res[c])][:4]
        if not ys:
            return "No numeric column to plot."
        kind = kind if kind in ("bar", "line", "scatter", "barh") else "bar"
        fig, ax = plt.subplots(figsize=(8, 4.5), dpi=120)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        ax.grid(axis="y", alpha=0.25)
        if kind == "scatter":
            ax.scatter(res[x], res[ys[0]], s=18, alpha=0.8)
            ax.set_ylabel(ys[0])
        elif kind == "line":
            for c in ys:
                ax.plot(res[x], res[c], marker="o", markersize=3, label=c)
        else:
            res.plot(x=x, y=ys, kind=kind, ax=ax, legend=len(ys) > 1, width=0.75)
        if len(ys) > 1 and kind == "line":
            ax.legend(frameon=False)
        ax.set_xlabel(x)
        ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}"))
        ax.set_title(title or f"{', '.join(ys)} by {x}", loc="left", fontsize=11)
        fig.autofmt_xdate()
        fig.tight_layout()
        fname = f"{uuid.uuid4().hex}.png"
        fig.savefig(os.path.join(self.chart_dir, fname))
        plt.close(fig)
        url = f"{self.public_base_url}/charts/{fname}"
        return f"![{title or 'chart'}]({url})\n\nChart: {url}"

    def chart_path(self, fname: str) -> Optional[str]:
        if not re.fullmatch(r"[a-f0-9]{32}\.png", fname or ""):
            return None
        p = os.path.join(self.chart_dir, fname)
        return p if os.path.exists(p) else None
