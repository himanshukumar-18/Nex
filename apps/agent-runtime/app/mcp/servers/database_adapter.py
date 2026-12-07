"""
NEX Built-in MCP Adapter — Strictly Read-Only Database Explorer Adapter (Step 16).

Security guarantees:
  - Connects ONLY when an explicit read-only DSN (`mcp_database_readonly_url` or
    factory override) is configured; fails closed otherwise.
  - Rejects any non-read-only SQL: only single `SELECT` / `WITH ... SELECT` / `EXPLAIN`
    statements are permitted (comments stripped, `;` chaining blocked, mutating/DDL/
    admin keywords rejected).
  - Executes queries under `READ ONLY` transaction / statement timeout and row caps.
  - Redacts potentially sensitive column values (password, secret, token, private_key).
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any
from urllib.parse import urlparse

from app.core.config import Settings
from app.core.config import settings as global_settings
from app.mcp.security import scrub_secrets_from_text

from mcp.server.fastmcp import FastMCP

_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_SQL_BLOCK_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_FORBIDDEN_SQL_KEYWORDS_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|COPY|CALL|DO|EXECUTE|VACUUM|ATTACH|DETACH|REPLACE|MERGE|LOCK)\b",
    re.IGNORECASE,
)
_TABLE_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
_SENSITIVE_COL_HINTS = ("password", "secret", "token", "api_key", "private_key", "credential")


def validate_readonly_sql(sql: str) -> str:
    """Validate SQL strictly permits a single read-only SELECT, WITH, or EXPLAIN query."""
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("SQL query cannot be empty.")

    stripped = _SQL_BLOCK_COMMENT_RE.sub(" ", sql)
    stripped = _SQL_LINE_COMMENT_RE.sub(" ", stripped).strip()

    # Strip single trailing semicolon, forbid embedded semicolons
    if stripped.endswith(";"):
        stripped = stripped[:-1].strip()
    if ";" in stripped or not stripped:
        raise ValueError("Multiple SQL statements or empty statements are forbidden.")

    first_token = stripped.split(None, 1)[0].upper()
    if first_token not in ("SELECT", "WITH", "EXPLAIN"):
        raise ValueError(
            f"SQL statement starting with '{first_token}' is forbidden; only SELECT/WITH/EXPLAIN allowed."
        )

    if _FORBIDDEN_SQL_KEYWORDS_RE.search(stripped):
        raise ValueError("SQL query contains mutating or administrative keywords forbidden by read-only policy.")

    return stripped


def _mask_sensitive_row(row: dict[str, Any]) -> dict[str, Any]:
    masked: dict[str, Any] = {}
    for col, val in row.items():
        cl = str(col).lower()
        if any(hint in cl for hint in _SENSITIVE_COL_HINTS):
            masked[col] = "[REDACTED]"
        elif isinstance(val, str):
            masked[col] = scrub_secrets_from_text(val[:512])
        else:
            masked[col] = val
    return masked


def _is_sqlite_dsn(dsn: str) -> bool:
    return dsn.startswith("sqlite:///") or dsn == ":memory:"


def _resolve_sqlite_path(dsn: str) -> str:
    if dsn == ":memory:":
        return ":memory:"
    return dsn[len("sqlite:///") :]


def _extract_dsn(readonly_dsn: str | None, cfg: Settings) -> str:
    if readonly_dsn is not None:
        return readonly_dsn.strip()
    raw = cfg.mcp_database_readonly_url
    if raw is None:
        return ""
    if hasattr(raw, "get_secret_value"):
        return str(raw.get_secret_value()).strip()
    return str(raw).strip()


def build_database_mcp_server(
    *,
    cfg: Settings | None = None,
    readonly_dsn: str | None = None,
) -> FastMCP:
    """Construct a strictly read-only SQL/Schema inspector FastMCP server."""
    effective_cfg = cfg or global_settings
    dsn = _extract_dsn(readonly_dsn, effective_cfg)

    def _require_dsn() -> str:
        if not dsn:
            raise RuntimeError(
                "Database MCP adapter is disabled because mcp_database_readonly_url is not configured."
            )
        return dsn

    mcp_srv = FastMCP("nex-database-adapter")

    @mcp_srv.tool()
    def list_tables() -> dict[str, Any]:
        """Read-only: List user tables/views in the configured read-only database."""
        target_dsn = _require_dsn()
        if _is_sqlite_dsn(target_dsn):
            path = _resolve_sqlite_path(target_dsn)
            uri = f"file:{path}?mode=ro" if path != ":memory:" else path
            conn = sqlite3.connect(uri, uri=(path != ":memory:"), timeout=3.0)
            try:
                cur = conn.execute(
                    "SELECT name, type FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
                tables = [{"schema": "main", "name": r[0], "type": r[1]} for r in cur.fetchall()]
                return {"engine": "sqlite", "tables": tables}
            finally:
                conn.close()

        parsed = urlparse(target_dsn)
        if not parsed.scheme.startswith("postgres"):
            raise ValueError("Only PostgreSQL (and SQLite for tests) read-only DSNs are supported.")

        import psycopg

        with psycopg.connect(target_dsn, autocommit=True) as pg_conn:
            with pg_conn.cursor() as pg_cur:
                pg_cur.execute(
                    "SELECT table_schema, table_name, table_type "
                    "FROM information_schema.tables "
                    "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
                    "ORDER BY table_schema, table_name LIMIT 200"
                )
                tables = [
                    {"schema": r[0], "name": r[1], "type": r[2]}
                    for r in pg_cur.fetchall()
                ]
        return {"engine": "postgresql", "tables": tables}

    @mcp_srv.tool()
    def describe_table(table_name: str, schema_name: str = "public") -> dict[str, Any]:
        """Read-only: Return columns and data types for a validated table name."""
        target_dsn = _require_dsn()
        clean_table = (table_name or "").strip()
        clean_schema = (schema_name or "public").strip()
        if not _TABLE_IDENT_RE.match(clean_table) or not _TABLE_IDENT_RE.match(clean_schema):
            raise ValueError("Invalid SQL identifier for table_name or schema_name.")

        if _is_sqlite_dsn(target_dsn):
            path = _resolve_sqlite_path(target_dsn)
            uri = f"file:{path}?mode=ro" if path != ":memory:" else path
            conn = sqlite3.connect(uri, uri=(path != ":memory:"), timeout=3.0)
            try:
                cur = conn.execute(f'PRAGMA table_info("{clean_table}")')
                cols = [
                    {
                        "name": r[1],
                        "type": r[2],
                        "nullable": not bool(r[3]),
                        "primary_key": bool(r[5]),
                    }
                    for r in cur.fetchall()
                ]
                return {"table": clean_table, "columns": cols}
            finally:
                conn.close()

        import psycopg

        with psycopg.connect(target_dsn, autocommit=True) as pg_conn:
            with pg_conn.cursor() as pg_cur:
                pg_cur.execute(
                    "SELECT column_name, data_type, is_nullable "
                    "FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                    (clean_schema, clean_table),
                )
                cols = [
                    {"name": r[0], "type": r[1], "nullable": r[2] == "YES"}
                    for r in pg_cur.fetchall()
                ]
        return {"schema": clean_schema, "table": clean_table, "columns": cols}

    @mcp_srv.tool()
    def run_readonly_query(sql: str, max_rows: int = 50) -> dict[str, Any]:
        """Read-only: Execute a single validated SELECT/WITH/EXPLAIN query with row cap."""
        target_dsn = _require_dsn()
        safe_sql = validate_readonly_sql(sql)
        cap = max(1, min(int(max_rows), 200))

        if _is_sqlite_dsn(target_dsn):
            path = _resolve_sqlite_path(target_dsn)
            uri = f"file:{path}?mode=ro" if path != ":memory:" else path
            conn = sqlite3.connect(uri, uri=(path != ":memory:"), timeout=3.0)
            conn.row_factory = sqlite3.Row
            try:
                cur = conn.execute("PRAGMA query_only = ON")
                cur.close()
                cur = conn.execute(safe_sql)
                fetched = cur.fetchmany(cap + 1)
                truncated = len(fetched) > cap
                rows = [_mask_sensitive_row(dict(r)) for r in fetched[:cap]]
                return {"rows": rows, "row_count": len(rows), "truncated": truncated}
            finally:
                conn.close()

        import psycopg

        with psycopg.connect(target_dsn) as pg_conn:
            with pg_conn.cursor() as pg_cur:
                pg_cur.execute("SET TRANSACTION READ ONLY")
                pg_cur.execute("SET LOCAL statement_timeout = 3000")
                pg_cur.execute(safe_sql)
                col_names = [
                    str(getattr(desc, "name", None) or desc[0])
                    for desc in (pg_cur.description or [])
                ]
                fetched = pg_cur.fetchmany(cap + 1)
                truncated = len(fetched) > cap
                rows = [
                    _mask_sensitive_row(dict(zip(col_names, r, strict=False)))
                    for r in fetched[:cap]
                ]
                return {"rows": rows, "row_count": len(rows), "truncated": truncated}

    return mcp_srv
