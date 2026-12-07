"""Read-only SQL MCP server for MySQL, MariaDB, Microsoft SQL Server, Oracle (and SQLite
for testing).

Claude connects to this server (stdio by default, streamable HTTP with --http) and can
inspect the schema and run SELECT queries. Writes are blocked by several independent
layers:

1. A SQL lexer strips comments, then only a single SELECT / WITH statement is accepted
   and write-capable keywords (INSERT, UPDATE, DELETE, DROP, ...) are rejected as whole
   words, outside string literals.
2. ALLOWED_TABLES (optional) limits which tables can be seen and queried.
3. The session is made read-only where the database supports it
   (MySQL/MariaDB: SET SESSION TRANSACTION READ ONLY; Oracle: SET TRANSACTION READ ONLY
   at the start of every transaction; SQLite: PRAGMA query_only).
4. Every transaction is rolled back after reading.
5. You should still connect with a database user that only has SELECT rights (see README).

Configuration comes from environment variables or a .env file next to this script.
One database: DATABASE_URL. Several databases behind one server: DB_<NAME>_URL per
database (multi-database mode; every tool then takes a `database` argument).
Run `python server.py` (stdio) or `python server.py --http`.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

import sqlalchemy as sa
from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.url import URL, make_url
from sqlalchemy.exc import ArgumentError, DBAPIError, NoSuchModuleError, SQLAlchemyError

BASE_DIR = Path(__file__).resolve().parent

logger = logging.getLogger("sql_mcp")


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------


class ConfigError(Exception):
    """Raised when the environment configuration is missing or invalid."""


SUPPORTED_DIALECTS = {"mysql", "mariadb", "mssql", "oracle", "sqlite"}

# An unquoted Oracle schema (user) name, as accepted by ORACLE_SCHEMA.
_ORACLE_SCHEMA_RE = re.compile(r"[A-Za-z][A-Za-z0-9_$#]{0,127}")
_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class Settings:
    """Server settings. Build with Settings.from_env() or directly in tests."""

    # repr=False keeps the password out of any accidental repr()/log of the settings.
    database_url: str = field(repr=False)
    max_rows: int = 500
    query_timeout_seconds: int = 30
    allowed_tables: tuple[str, ...] = ()
    server_name: str = "sql-database"
    host: str = "127.0.0.1"
    port: int = 8000
    # Bearer token required in --http mode (MCP_AUTH_TOKEN). repr=False: never printed.
    auth_token: str | None = field(default=None, repr=False)
    business_notes_path: Path = BASE_DIR / "business_notes.md"
    query_log_path: Path = BASE_DIR / "queries.log"
    # Oracle only. ORACLE_SCHEMA: the schema to work in when the (read-only) user
    # doesn't own the tables (ALTER SESSION SET CURRENT_SCHEMA on every connection).
    oracle_schema: str | None = None
    # Oracle only. Thick mode (needs Oracle Instant Client) is required for Oracle 11g;
    # the default thin mode needs no client install and supports Oracle 12.1 and later.
    oracle_thick_mode: bool = False
    oracle_client_lib_dir: str | None = None

    def __post_init__(self) -> None:
        for name in ("business_notes_path", "query_log_path"):  # accept str too
            object.__setattr__(self, name, Path(getattr(self, name)))
        object.__setattr__(self, "allowed_tables", tuple(self.allowed_tables))
        if self.max_rows < 1:
            raise ConfigError("MAX_ROWS must be at least 1.")
        if self.query_timeout_seconds < 1:
            raise ConfigError("QUERY_TIMEOUT_SECONDS must be at least 1.")
        if not 0 < self.port < 65536:
            raise ConfigError("PORT must be between 1 and 65535.")
        url = self.url  # validates the URL
        if url.get_backend_name() not in SUPPORTED_DIALECTS:
            raise ConfigError(
                f"Unsupported database '{url.get_backend_name()}'. Use mysql+pymysql://, "
                "mariadb+pymysql://, mssql+pyodbc://, oracle+oracledb:// or sqlite:///."
            )
        if self.oracle_schema is not None and not _ORACLE_SCHEMA_RE.fullmatch(
            self.oracle_schema
        ):
            raise ConfigError(
                "ORACLE_SCHEMA must be a plain schema name (letters, digits, _ $ #, "
                f"starting with a letter), got {self.oracle_schema!r}."
            )

    @property
    def url(self) -> URL:
        """The parsed DATABASE_URL. Relative SQLite paths resolve next to server.py."""
        try:
            url = make_url(self.database_url)
        except (ArgumentError, ValueError):
            # Never echo the URL itself: it contains the password.
            raise ConfigError(
                "DATABASE_URL could not be parsed. Expected e.g. "
                "mysql+pymysql://user:pass@host:3306/dbname (URL-encode special "
                "characters in the password)."
            ) from None
        if url.get_backend_name() == "sqlite" and url.database not in (None, "", ":memory:"):
            db_path = Path(url.database)
            if not db_path.is_absolute():
                url = url.set(database=str(BASE_DIR / db_path))
        if url.drivername == "oracle":
            # Plain oracle:// means cx_Oracle on SQLAlchemy 2.0; use python-oracledb.
            url = url.set(drivername="oracle+oracledb")
        return url

    @property
    def safe_url(self) -> str:
        """DATABASE_URL with the password masked, safe to log."""
        url = self.url
        if url.get_backend_name() == "sqlite":
            return f"{url.drivername}:///{url.database or ':memory:'}"
        return url.render_as_string(hide_password=True)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        """Read settings from environment variables (call load_dotenv first if wanted)."""
        env = dict(os.environ if env is None else env)
        database_url = env.get("DATABASE_URL", "").strip()
        if not database_url:
            raise ConfigError(
                "DATABASE_URL is not set. Copy .env.example to .env and fill it in, or "
                "set DATABASE_URL in the env block of claude_desktop_config.json."
            )

        def _int(name: str, default: int) -> int:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                raise ConfigError(f"{name} must be a whole number, got {raw!r}.") from None

        def _path(name: str, default: Path) -> Path:
            raw = env.get(name, "").strip()
            if not raw:
                return default
            path = Path(raw)
            return path if path.is_absolute() else BASE_DIR / path

        allowed = tuple(
            t.strip() for t in env.get("ALLOWED_TABLES", "").split(",") if t.strip()
        )
        return cls(
            database_url=database_url,
            max_rows=_int("MAX_ROWS", 500),
            query_timeout_seconds=_int("QUERY_TIMEOUT_SECONDS", 30),
            allowed_tables=allowed,
            server_name=env.get("SERVER_NAME", "").strip() or "sql-database",
            host=env.get("HOST", "").strip() or "127.0.0.1",
            port=_int("PORT", 8000),
            auth_token=env.get("MCP_AUTH_TOKEN", "").strip() or None,
            business_notes_path=_path("BUSINESS_NOTES_PATH", BASE_DIR / "business_notes.md"),
            query_log_path=_path("QUERY_LOG_PATH", BASE_DIR / "queries.log"),
            oracle_schema=env.get("ORACLE_SCHEMA", "").strip() or None,
            oracle_thick_mode=env.get("ORACLE_THICK_MODE", "").strip().lower() in _TRUE_WORDS,
            oracle_client_lib_dir=env.get("ORACLE_CLIENT_LIB_DIR", "").strip() or None,
        )


_DB_URL_KEY_RE = re.compile(r"DB_([A-Za-z0-9_]+)_URL")
# Per-database options: DB_<NAME>_<OPTION> overrides <OPTION> for that database only.
_PER_DATABASE_OPTIONS = ("ALLOWED_TABLES", "ORACLE_SCHEMA", "BUSINESS_NOTES_PATH")


@dataclass(frozen=True)
class DatabaseEntry:
    """One database in multi-database mode."""

    name: str  # lower-case, as Claude passes it in `database`
    settings: Settings
    description: str = ""


def databases_from_env(env: dict[str, str] | None = None) -> list[DatabaseEntry]:
    """Read multi-database mode settings: one DB_<NAME>_URL per database.

    Returns an empty list when no DB_<NAME>_URL is set (single-database mode). Each
    database may also set DB_<NAME>_ALLOWED_TABLES, DB_<NAME>_ORACLE_SCHEMA,
    DB_<NAME>_BUSINESS_NOTES_PATH and DB_<NAME>_DESCRIPTION. Its business notes default
    to business_notes_<name>.md when that file exists, else to BUSINESS_NOTES_PATH.
    Every other setting (MAX_ROWS, timeout, token, ...) is shared.
    """
    env = dict(os.environ if env is None else env)
    keys = sorted(
        (m.group(1), key) for key in env
        if (m := _DB_URL_KEY_RE.fullmatch(key)) and env[key].strip()
    )
    if not keys:
        return []
    if env.get("DATABASE_URL", "").strip():
        raise ConfigError(
            "Both DATABASE_URL and DB_<NAME>_URL are set. Use DATABASE_URL for one "
            "database, or only DB_<NAME>_URL lines for several."
        )
    entries: list[DatabaseEntry] = []
    seen: set[str] = set()
    for raw_name, key in keys:
        name = raw_name.lower()
        if name in seen:
            raise ConfigError(f"The database name '{name}' is used twice ({key}).")
        seen.add(name)
        per_db = dict(env)
        per_db["DATABASE_URL"] = env[key]
        for option in _PER_DATABASE_OPTIONS:
            value = env.get(f"DB_{raw_name}_{option}", "").strip()
            if not value and option == "BUSINESS_NOTES_PATH":
                own = BASE_DIR / f"business_notes_{name}.md"
                value = str(own) if own.exists() else env.get(option, "")
            # ALLOWED_TABLES and ORACLE_SCHEMA never fall back to a shared value
            per_db[option] = value
        try:
            settings = Settings.from_env(per_db)
        except ConfigError as exc:
            raise ConfigError(f"Database '{name}' ({key}): {exc}") from None
        entries.append(DatabaseEntry(
            name=name,
            settings=settings,
            description=env.get(f"DB_{raw_name}_DESCRIPTION", "").strip(),
        ))
    return entries


# --------------------------------------------------------------------------------------
# JSON conversion
# --------------------------------------------------------------------------------------

_MAX_BINARY_BYTES = 256


def to_json_safe(value: Any) -> Any:
    """Convert a database value into something json.dumps can serialise.

    - Decimal: int when integral, float when it has <= 15 significant digits
      (exact round trip), otherwise a string so no precision is lost.
    - date / datetime / time: ISO 8601 strings.
    - timedelta (MySQL TIME columns): "[-]HH:MM:SS[.ffffff]".
    - bytes / bytearray / memoryview: "0x" + hex (truncated after 256 bytes).
    - UUID: canonical string. NaN / Infinity: strings ("nan", "inf").
    - Anything else unknown: str(value).
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            return str(value)
        if value == value.to_integral_value():
            return int(value)
        if len(value.as_tuple().digits) <= 15:
            return float(value)
        return str(value)
    if isinstance(value, datetime):  # must come before date: datetime is a date
        return value.isoformat()
    if isinstance(value, (date, dt_time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return _format_timedelta(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        text = "0x" + raw[:_MAX_BINARY_BYTES].hex()
        if len(raw) > _MAX_BINARY_BYTES:
            text += f"... ({len(raw)} bytes total)"
        return text
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(k): to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_json_safe(v) for v in value]
    return str(value)


def _format_timedelta(value: timedelta) -> str:
    """Format a timedelta as [-]HH:MM:SS[.ffffff] (hours may exceed 24)."""
    total_us = (value.days * 86400 + value.seconds) * 1_000_000 + value.microseconds
    sign = "-" if total_us < 0 else ""
    total_us = abs(total_us)
    seconds, micro = divmod(total_us, 1_000_000)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    text = f"{sign}{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{text}.{micro:06d}" if micro else text


# --------------------------------------------------------------------------------------
# SQL safety: lexer and read-only checks
# --------------------------------------------------------------------------------------


class UnsafeQueryError(Exception):
    """Raised when a query is rejected by the read-only safety checks."""


# Spec list, plus a few dialect-specific statements/functions that can write, read
# server files, reach other servers, or change the session/database context.
BLOCKED_KEYWORDS = frozenset(
    {
        # required
        "INSERT", "UPDATE", "DELETE", "MERGE", "DROP", "ALTER", "CREATE", "TRUNCATE",
        "GRANT", "REVOKE", "EXEC", "EXECUTE", "CALL", "INTO", "REPLACE", "LOAD",
        "HANDLER", "LOCK", "SET",
        # extra hardening
        "DENY", "RENAME", "UPSERT", "COMMIT", "ROLLBACK", "SAVEPOINT", "BEGIN",
        "OUTFILE", "DUMPFILE", "LOAD_FILE", "SHUTDOWN", "KILL", "RECONFIGURE",
        "DBCC", "BACKUP", "RESTORE", "BULK", "OPENROWSET", "OPENQUERY",
        "OPENDATASOURCE", "WAITFOR", "USE", "ATTACH", "DETACH", "PRAGMA", "VACUUM",
        # SQL Server lock hints that hold locks writers would wait on (NOLOCK is fine)
        "UPDLOCK", "XLOCK", "TABLOCK", "TABLOCKX", "HOLDLOCK",
    }
)

# Read-only, but able to slow down or block the live database (and the website using
# it) for everyone else. A normal reporting query never needs them.
DISRUPTIVE_WORDS: dict[str, str] = {
    "SLEEP": "it only keeps the database busy. Remove it.",
    "BENCHMARK": "it only keeps the database busy. Remove it.",
    "GET_LOCK": "named locks can block the live application. Remove it.",
    "RELEASE_LOCK": "named locks are not used by this read-only server. Remove it.",
    "RELEASE_ALL_LOCKS": "named locks are not used by this read-only server. Remove it.",
    "SHARE": "FOR SHARE / LOCK IN SHARE MODE make writers wait. A plain SELECT reads "
             "the same data without locking: remove the locking clause.",
}

# Words that usually mean the query was written for another dialect, with a fix.
_WRONG_DIALECT_HINTS: dict[str, dict[str, str]] = {
    "mssql": {
        "LIMIT": "SQL Server has no LIMIT: use SELECT TOP (n) ... ORDER BY ..., or "
                 "ORDER BY ... OFFSET 0 ROWS FETCH NEXT n ROWS ONLY.",
        "NOW": "SQL Server has no NOW(): use GETDATE() or SYSDATETIME().",
        "CURDATE": "SQL Server has no CURDATE(): use CAST(GETDATE() AS date).",
        "DATE_FORMAT": "SQL Server has no DATE_FORMAT(): use FORMAT(d, 'yyyy-MM').",
        "DATE_SUB": "SQL Server has no DATE_SUB(): use DATEADD(day, -n, d).",
        "DATE_ADD": "SQL Server has no DATE_ADD(): use DATEADD(day, n, d).",
        "IFNULL": "SQL Server has no IFNULL(): use ISNULL() or COALESCE().",
    },
    "mysql": {
        "TOP": "MySQL/MariaDB have no TOP: put LIMIT n at the end of the query.",
        "GETDATE": "MySQL/MariaDB have no GETDATE(): use NOW() or CURDATE().",
        "DATEADD": "MySQL/MariaDB have no DATEADD(): use DATE_ADD(d, INTERVAL n DAY).",
        "ISNULL": "In MySQL/MariaDB ISNULL(x) only tests for NULL: use IFNULL(x, y) or "
                  "COALESCE(x, y).",
        "FORMAT": "In MySQL/MariaDB FORMAT() formats numbers: for dates use "
                  "DATE_FORMAT(d, '%Y-%m').",
    },
    "oracle": {
        "LIMIT": "Oracle has no LIMIT: use ORDER BY ... FETCH FIRST n ROWS ONLY "
                 "(Oracle 12c+), or on 11g SELECT * FROM (...) WHERE ROWNUM <= n.",
        "TOP": "Oracle has no TOP: use ORDER BY ... FETCH FIRST n ROWS ONLY.",
        "NOW": "Oracle has no NOW(): use SYSDATE or SYSTIMESTAMP.",
        "GETDATE": "Oracle has no GETDATE(): use SYSDATE or SYSTIMESTAMP.",
        "CURDATE": "Oracle has no CURDATE(): use TRUNC(SYSDATE).",
        "DATE_FORMAT": "Oracle has no DATE_FORMAT(): use TO_CHAR(d, 'YYYY-MM').",
        "FORMAT": "Oracle has no FORMAT(): use TO_CHAR(d, 'YYYY-MM').",
        "DATE_SUB": "Oracle has no DATE_SUB(): use d - n (days) or ADD_MONTHS(d, -n).",
        "DATE_ADD": "Oracle has no DATE_ADD(): use d + n (days) or ADD_MONTHS(d, n).",
        "DATEADD": "Oracle has no DATEADD(): use d + n (days) or ADD_MONTHS(d, n).",
        "DATEDIFF": "Oracle has no DATEDIFF(): subtract dates (b - a gives days).",
        "IFNULL": "Oracle has no IFNULL(): use NVL(x, y) or COALESCE(x, y).",
        "ISNULL": "Oracle has no ISNULL(): use NVL(x, y) or COALESCE(x, y).",
    },
}


def wrong_dialect_hint(tokens: Sequence[Token], family: str) -> str:
    """Return a hint if a failed query uses syntax from another SQL dialect."""
    hints = _WRONG_DIALECT_HINTS.get(family, {})
    found = []
    for tok in tokens:
        hint = hints.get(tok.upper)
        if hint and hint not in found:
            found.append(hint)
    return (" Hint: " + " ".join(found)) if found else ""

# Words that end a table reference (so they are never mistaken for a table or alias).
_CLAUSE_WORDS = frozenset(
    {
        "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "FETCH", "UNION",
        "INTERSECT", "EXCEPT", "MINUS", "JOIN", "INNER", "LEFT", "RIGHT", "FULL",
        "OUTER", "CROSS", "NATURAL", "STRAIGHT_JOIN", "ON", "USING", "WINDOW", "WITH",
        "FOR", "LATERAL", "APPLY", "PIVOT", "UNPIVOT", "TABLESAMPLE", "INTO", "SELECT",
        "PARTITION", "FORCE", "IGNORE", "USE", "AS", "OPTION", "QUALIFY", "WHEN",
        "THEN", "ELSE", "END", "AND", "OR", "NOT", "SET", "VALUES", "RETURNING",
    }
)
_JOIN_WORDS = frozenset({"JOIN", "STRAIGHT_JOIN", "APPLY"})
_QUERY_START_WORDS = frozenset({"SELECT", "WITH", "VALUES"})

_WORD_RE = re.compile(r"[A-Za-z0-9_$@#\u0080-￿]+")
_NUMBER_RE = re.compile(r"[0-9][A-Za-z0-9_.]*(?:[eE][+-]?[0-9]+)?")


@dataclass(frozen=True, slots=True)
class Token:
    """One lexical token of a SQL statement (comments are dropped by the lexer)."""

    kind: str  # "word", "ident" (quoted identifier), "string", "number", "punct"
    text: str  # word/number/punct: as written; ident: unquoted name; string: ""
    pos: int  # offset in the original SQL

    @property
    def upper(self) -> str:
        return self.text.upper() if self.kind == "word" else ""

    def is_punct(self, char: str) -> bool:
        return self.kind == "punct" and self.text == char


def _skip_quoted(sql: str, start: int, quote: str, backslash_escapes: bool) -> int:
    """Return the index just past the closing quote of the literal starting at `start`."""
    i, n = start + 1, len(sql)
    while i < n:
        ch = sql[i]
        if backslash_escapes and ch == "\\":
            i += 2
            continue
        if ch == quote:
            if i + 1 < n and sql[i + 1] == quote:  # doubled quote = escaped quote
                i += 2
                continue
            return i + 1
        i += 1
    raise UnsafeQueryError(f"Unterminated {quote} quote in the query.")


_Q_QUOTE_CLOSERS = {"[": "]", "{": "}", "(": ")", "<": ">"}


def _skip_q_quote(sql: str, start: int) -> int:
    """Return the index just past an Oracle q'<d>...<d>' literal whose ' is at `start`."""
    if start + 1 >= len(sql) or sql[start + 1].isspace():
        raise UnsafeQueryError("Invalid Oracle q'...' string literal in the query.")
    closer = _Q_QUOTE_CLOSERS.get(sql[start + 1], sql[start + 1]) + "'"
    end = sql.find(closer, start + 2)
    if end == -1:
        raise UnsafeQueryError("Unterminated Oracle q'...' string literal in the query.")
    return end + 2


def tokenize(sql: str, family: str, backslash_escapes: bool = False) -> list[Token]:
    """Split SQL into tokens, dropping comments and masking string literal contents.

    family is "mysql" (MySQL/MariaDB), "mssql", "oracle" or "sqlite"; it decides comment
    syntax (`#` and `-- ` rules in MySQL), identifier quoting (`[...]` in SQL Server and
    SQLite, backticks outside Oracle) and Oracle's q'[...]' string literals.
    The lexer is deliberately conservative: when in doubt it exposes text as code, so
    the keyword checks see it.
    """
    mysql = family == "mysql"
    oracle = family == "oracle"
    tokens: list[Token] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        # -- line comment. In MySQL "--" only starts a comment when followed by
        # whitespace/control char ("1--1" is arithmetic there).
        if ch == "-" and sql.startswith("--", i):
            nxt = sql[i + 2] if i + 2 < n else " "
            if not mysql or nxt.isspace() or ord(nxt) < 32:
                end = sql.find("\n", i)
                i = n if end == -1 else end + 1
                continue
        if ch == "#" and mysql:
            end = sql.find("\n", i)
            i = n if end == -1 else end + 1
            continue
        if ch == "/" and sql.startswith("/*", i):
            if mysql and (sql.startswith("/*!", i) or sql.startswith("/*M!", i)):
                raise UnsafeQueryError(
                    "MySQL/MariaDB executable comments (/*! ... */) are not allowed."
                )
            end = sql.find("*/", i + 2)
            if end == -1:
                raise UnsafeQueryError("Unterminated /* comment in the query.")
            i = end + 2
            continue
        if ch == "'":
            end = _skip_quoted(sql, i, "'", backslash_escapes)
            tokens.append(Token("string", "", i))
            i = end
            continue
        if ch == '"':
            # MySQL (without ANSI_QUOTES) treats "..." as a string, others as identifier.
            end = _skip_quoted(sql, i, '"', backslash_escapes and mysql)
            tokens.append(Token("ident", sql[i + 1 : end - 1].replace('""', '"'), i))
            i = end
            continue
        if ch == "`" and not oracle:
            end = _skip_quoted(sql, i, "`", False)
            tokens.append(Token("ident", sql[i + 1 : end - 1].replace("``", "`"), i))
            i = end
            continue
        if ch == "[" and family in ("mssql", "sqlite"):
            end = _skip_quoted(sql, i, "]", False)
            tokens.append(Token("ident", sql[i + 1 : end - 1].replace("]]", "]"), i))
            i = end
            continue
        if ch.isdigit():
            match = _NUMBER_RE.match(sql, i)
            assert match is not None
            tokens.append(Token("number", match.group(), i))
            i = match.end()
            continue
        if ch.isalpha() or ch in "_@" or ord(ch) > 127 or (ch == "#" and not mysql):
            match = _WORD_RE.match(sql, i)
            assert match is not None
            if (
                oracle
                and match.group().upper() in ("Q", "NQ")
                and sql.startswith("'", match.end())
            ):
                # Oracle alternative quoting: q'[...]', Q'{...}', nq'!...!'
                tokens.append(Token("string", "", i))
                i = _skip_q_quote(sql, match.end())
                continue
            tokens.append(Token("word", match.group(), i))
            i = match.end()
            continue
        tokens.append(Token("punct", ch, i))
        i += 1
    return tokens


def check_read_only(tokens: Sequence[Token]) -> int | None:
    """Validate that tokens form a single read-only SELECT/WITH statement.

    Returns the offset of a single trailing semicolon (to cut it off), or None.
    Raises UnsafeQueryError with a message Claude can act on.
    """
    if not tokens:
        raise UnsafeQueryError("The query is empty (or contains only comments).")
    semicolons = [k for k, t in enumerate(tokens) if t.is_punct(";")]
    trailing: int | None = None
    if semicolons:
        if len(semicolons) > 1 or semicolons[0] != len(tokens) - 1:
            raise UnsafeQueryError(
                "Only one statement per call is allowed. Remove the extra ';' and run "
                "each query separately."
            )
        trailing = tokens[-1].pos
        tokens = tokens[:-1]
        if not tokens:
            raise UnsafeQueryError("The query is empty (or contains only comments).")

    first = tokens[0]
    if first.upper not in ("SELECT", "WITH"):
        shown = first.text if first.kind != "string" else "a string literal"
        raise UnsafeQueryError(
            f"Only SELECT queries (optionally starting with WITH) are allowed; this "
            f"query starts with '{shown}'. This server is read-only."
        )

    for k, tok in enumerate(tokens):
        word = tok.upper
        if word not in BLOCKED_KEYWORDS:
            continue
        # REPLACE(str, from, to) is a read-only string function; the REPLACE
        # *statement* can only appear at the start, which is already ruled out.
        if word == "REPLACE" and k + 1 < len(tokens) and tokens[k + 1].is_punct("("):
            continue
        raise UnsafeQueryError(
            f"The keyword {word} is not allowed: this server only runs read-only SELECT "
            "queries. (Keywords inside quoted strings and column names such as "
            "updated_at are fine.)"
        )
    for tok in tokens:
        reason = DISRUPTIVE_WORDS.get(tok.upper)
        if reason:
            raise UnsafeQueryError(f"{tok.upper} is not allowed: {reason}")
    return trailing


# Oracle packages and types that can write, run dynamic SQL, sleep, reach the network or
# read server files from inside a SELECT. DBMS_LOB and DBMS_RANDOM only offer read-only
# functions in a query and are common in reporting SQL, so they stay available.
_ORACLE_BLOCKED_PREFIXES = ("DBMS_", "UTL_", "OWA_", "APEX_", "CTX_")
_ORACLE_ALLOWED_PACKAGES = frozenset({"DBMS_LOB", "DBMS_RANDOM"})
_ORACLE_BLOCKED_WORDS = frozenset(
    {"DECLARE", "HTTPURITYPE", "DBURITYPE", "XDBURITYPE", "URIFACTORY", "HTP", "HTF"}
)


def check_oracle_rules(tokens: Sequence[Token]) -> None:
    """Oracle-only checks: no database links and no risky built-in packages."""
    for tok in tokens:
        if tok.kind == "word" and "@" in tok.text:
            raise UnsafeQueryError(
                "Database links (table@link) are not allowed: query only this database."
            )
        if tok.kind not in ("word", "ident"):
            continue
        name = tok.text.upper()
        if name in _ORACLE_BLOCKED_WORDS or (
            name.startswith(_ORACLE_BLOCKED_PREFIXES) and name not in _ORACLE_ALLOWED_PACKAGES
        ):
            raise UnsafeQueryError(
                f"{name} is not allowed: this server only runs plain read-only SELECT "
                "queries (built-in packages such as DBMS_*/UTL_* are blocked; DBMS_LOB "
                "and DBMS_RANDOM are fine)."
            )


# --------------------------------------------------------------------------------------
# SQL safety: ALLOWED_TABLES
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TableRef:
    """A table (or table-valued function) referenced after FROM / JOIN."""

    parts: tuple[str, ...]
    is_function: bool = False

    @property
    def schema(self) -> str | None:
        return ".".join(self.parts[:-1]) or None

    @property
    def name(self) -> str:
        return self.parts[-1]

    def __str__(self) -> str:
        return ".".join(self.parts)


class TablePolicy:
    """The ALLOWED_TABLES allow-list. Empty means every table is allowed."""

    def __init__(self, entries: Sequence[str]) -> None:
        parsed: set[tuple[str | None, str]] = set()
        for entry in entries:
            cleaned = entry.strip().strip("`\"[]").lower()
            if not cleaned:
                continue
            schema, _, table = cleaned.rpartition(".")
            parsed.add((schema.strip("`\"[]") or None, table.strip("`\"[]")))
        self._entries = frozenset(parsed)
        self.display = ", ".join(sorted(e.strip() for e in entries if e.strip()))

    @property
    def enabled(self) -> bool:
        return bool(self._entries)

    @property
    def table_names(self) -> frozenset[str]:
        """Lower-cased table names in the allow-list (ignoring schema)."""
        return frozenset(table for _, table in self._entries)

    def allows(self, schema: str | None, table: str, default_schema: str | None) -> bool:
        """True if schema.table may be seen/queried. schema=None means the default."""
        if not self.enabled:
            return True
        table_l = table.lower()
        schema_l = schema.lower() if schema else None
        default_l = default_schema.lower() if default_schema else None
        if (schema_l, table_l) in self._entries:
            return True
        if schema_l is None or schema_l == default_l:
            return (None, table_l) in self._entries or (default_l, table_l) in self._entries
        return False


def _match_parens(tokens: Sequence[Token]) -> dict[int, int]:
    """Map the index of each '(' to the index of its matching ')'."""
    matches: dict[int, int] = {}
    stack: list[int] = []
    for k, tok in enumerate(tokens):
        if tok.is_punct("("):
            stack.append(k)
        elif tok.is_punct(")"):
            if not stack:
                raise UnsafeQueryError("Unbalanced parentheses in the query.")
            matches[stack.pop()] = k
    if stack:
        raise UnsafeQueryError("Unbalanced parentheses in the query.")
    return matches


def _opens_query(tokens: Sequence[Token], k: int) -> bool:
    """True if the '(' at index k starts a subquery, e.g. "(SELECT" or "((WITH"."""
    j = k + 1
    while j < len(tokens) and tokens[j].is_punct("("):
        j += 1
    return j < len(tokens) and tokens[j].upper in _QUERY_START_WORDS


def _query_context(tokens: Sequence[Token]) -> list[bool]:
    """For each token, whether it sits directly in a query (not inside a function call).

    Used to tell `FROM orders` apart from `EXTRACT(YEAR FROM order_date)`.
    """
    result: list[bool] = []
    stack = [True]
    for k, tok in enumerate(tokens):
        if tok.is_punct("("):
            result.append(stack[-1])
            stack.append(_opens_query(tokens, k))
        elif tok.is_punct(")"):
            if len(stack) > 1:
                stack.pop()
            result.append(stack[-1])
        else:
            result.append(stack[-1])
    return result


def _cte_names(tokens: Sequence[Token], parens: dict[int, int]) -> set[str]:
    """Names defined in WITH clauses: `WITH name [(cols)] AS (`."""
    names: set[str] = set()
    for k, tok in enumerate(tokens):
        if tok.kind not in ("word", "ident") or k == 0:
            continue
        prev = tokens[k - 1]
        if not (prev.upper in ("WITH", "RECURSIVE") or prev.is_punct(",")):
            continue
        j = k + 1
        if j < len(tokens) and tokens[j].is_punct("("):
            j = parens.get(j, len(tokens)) + 1
        if (
            j + 1 < len(tokens)
            and tokens[j].upper == "AS"
            and tokens[j + 1].is_punct("(")
        ):
            names.add(tok.text.lower())
    return names


def _parse_table_list(
    tokens: Sequence[Token], j: int, parens: dict[int, int], refs: list[TableRef]
) -> None:
    """Collect table references starting at index j (just after FROM or JOIN)."""
    n = len(tokens)
    while j < n:
        tok = tokens[j]
        if tok.upper in ("LATERAL", "ONLY"):
            j += 1
            continue
        if tok.is_punct("("):
            if not _opens_query(tokens, j):
                raise UnsafeQueryError(
                    "Parenthesised table lists are not supported while ALLOWED_TABLES is "
                    "set. Write the joins without wrapping tables in parentheses."
                )
            j = parens.get(j, n - 1) + 1  # derived table: its own FROM is scanned too
        elif tok.kind in ("word", "ident") and tok.upper not in _CLAUSE_WORDS:
            parts = [tok.text]
            j += 1
            while (
                j + 1 < n
                and tokens[j].is_punct(".")
                and tokens[j + 1].kind in ("word", "ident")
            ):
                parts.append(tokens[j + 1].text)
                j += 2
            if j < n and tokens[j].is_punct("("):
                refs.append(TableRef(tuple(parts), is_function=True))
                j = parens.get(j, n - 1) + 1
            else:
                refs.append(TableRef(tuple(parts)))
        else:
            return
        # optional alias: [AS] alias [(column list)]
        if j < n and tokens[j].upper == "AS":
            j += 2
        elif j < n and (
            tokens[j].kind == "ident"
            or (tokens[j].kind == "word" and tokens[j].upper not in _CLAUSE_WORDS)
        ):
            j += 1
        if j < n and tokens[j].is_punct("("):
            j = parens.get(j, n - 1) + 1
        if j < n and tokens[j].is_punct(","):
            j += 1
            continue
        return


def find_table_refs(tokens: Sequence[Token]) -> tuple[list[TableRef], set[str]]:
    """Return (tables referenced after FROM/JOIN, CTE names defined in the query)."""
    parens = _match_parens(tokens)
    in_query = _query_context(tokens)
    refs: list[TableRef] = []
    for k, tok in enumerate(tokens):
        word = tok.upper
        if word == "FROM":
            if not in_query[k]:
                continue  # EXTRACT(YEAR FROM d), TRIM(x FROM y), SUBSTRING(s FROM 2)
            # "a IS [NOT] DISTINCT FROM b" is a comparison, not a table list
            if k >= 2 and tokens[k - 1].upper == "DISTINCT" and tokens[k - 2].upper in (
                "IS",
                "NOT",
            ):
                continue
            _parse_table_list(tokens, k + 1, parens, refs)
        elif word in _JOIN_WORDS:
            _parse_table_list(tokens, k + 1, parens, refs)
    return refs, _cte_names(tokens, parens)


def check_table_access(
    tokens: Sequence[Token],
    policy: TablePolicy,
    default_schema: str | None,
    known_tables: set[str],
) -> None:
    """Reject the query if it touches a table outside ALLOWED_TABLES.

    Two independent checks:
    A. every table after FROM / JOIN must be allowed (or be a CTE defined in the query);
    B. no identifier anywhere may name a known table/view that isn't allowed (catches
       references the FROM parser can't follow, at the cost of rare false positives
       when a column shares its name with a hidden table).
    """
    if not policy.enabled:
        return
    refs, ctes = find_table_refs(tokens)
    for ref in refs:
        if ref.is_function:
            raise UnsafeQueryError(
                f"Table-valued functions ({ref}) are not allowed while ALLOWED_TABLES is "
                f"set. Allowed tables: {policy.display}."
            )
        if ref.schema is None and (ref.name.lower() in ctes or ref.name.upper() == "DUAL"):
            continue
        if not policy.allows(ref.schema, ref.name, default_schema):
            raise UnsafeQueryError(
                f"Table '{ref}' is not available. Allowed tables: {policy.display}."
            )
    hidden = {t for t in known_tables if t not in policy.table_names} - ctes
    for tok in tokens:
        if tok.kind in ("word", "ident") and tok.text.lower() in hidden:
            raise UnsafeQueryError(
                f"'{tok.text}' refers to a table that is not available. Allowed tables: "
                f"{policy.display}."
            )


def dialect_family(dialect_name: str) -> str:
    """Map a SQLAlchemy dialect name to the lexer family: mysql, mssql, oracle or sqlite."""
    return "mysql" if dialect_name in ("mysql", "mariadb") else dialect_name


def prepare_query(sql: str, family: str) -> tuple[str, list[list[Token]]]:
    """Run the read-only checks and return (sql_to_execute, token_streams).

    For MySQL/MariaDB the query is lexed twice: once with backslash escapes in string
    literals and once without (NO_BACKSLASH_ESCAPES), and must pass both, so a quoting
    trick that hides code from one interpretation is still seen by the other.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise UnsafeQueryError("The query is empty.")
    modes = (True, False) if family == "mysql" else (False,)
    streams: list[list[Token]] = []
    trailing_positions: set[int | None] = set()
    for backslash in modes:
        tokens = tokenize(sql, family, backslash_escapes=backslash)
        trailing_positions.add(check_read_only(tokens))
        if family == "oracle":
            check_oracle_rules(tokens)
        _match_parens(tokens)
        streams.append(tokens)
    if len(trailing_positions) != 1:
        raise UnsafeQueryError("Ambiguous string quoting; simplify the string literals.")
    trailing = trailing_positions.pop()
    to_run = sql[:trailing] if trailing is not None else sql
    return to_run.strip(), streams


# --------------------------------------------------------------------------------------
# Database access
# --------------------------------------------------------------------------------------


class DatabaseError(Exception):
    """A database failure, already turned into a message Claude can act on."""


DIALECT_TIPS: dict[str, list[str]] = {
    "mysql": [
        "Limit rows with LIMIT n (there is no TOP).",
        "Today: CURDATE(); now: NOW(). Date math: DATE_SUB(CURDATE(), INTERVAL 30 DAY).",
        "Month bucket: DATE_FORMAT(order_date, '%Y-%m'); year: YEAR(order_date).",
        "Quote identifiers with backticks: `order`.",
        "Prefer half-open date ranges: d >= '2026-10-01' AND d < '2026-11-01'.",
    ],
    "mariadb": [
        "Limit rows with LIMIT n (there is no TOP).",
        "Today: CURDATE(); now: NOW(). Date math: DATE_SUB(CURDATE(), INTERVAL 30 DAY).",
        "Month bucket: DATE_FORMAT(order_date, '%Y-%m'); year: YEAR(order_date).",
        "Quote identifiers with backticks: `order`.",
        "Prefer half-open date ranges: d >= '2026-10-01' AND d < '2026-11-01'.",
    ],
    "mssql": [
        "Limit rows with SELECT TOP (n) ... ORDER BY ... (LIMIT does not exist).",
        "Paging: ORDER BY ... OFFSET 0 ROWS FETCH NEXT n ROWS ONLY.",
        "Today: CAST(GETDATE() AS date); now: SYSDATETIME(). Date math: "
        "DATEADD(day, -30, GETDATE()); difference: DATEDIFF(day, a, b).",
        "Month bucket: FORMAT(order_date, 'yyyy-MM') or DATEFROMPARTS(YEAR(d), MONTH(d), 1).",
        "Quote identifiers with [brackets]. String concat: CONCAT(a, b) or a + b.",
        "Prefer half-open date ranges: d >= '2026-10-01' AND d < '2026-11-01'.",
    ],
    "oracle": [
        "Limit rows with ORDER BY ... FETCH FIRST n ROWS ONLY (Oracle 12c+; there is no "
        "LIMIT or TOP). On 11g: SELECT * FROM (... ORDER BY ...) WHERE ROWNUM <= n.",
        "A SELECT without a table needs FROM DUAL: SELECT SYSDATE FROM DUAL.",
        "Today: TRUNC(SYSDATE); now: SYSTIMESTAMP. Date math: SYSDATE - 30, "
        "ADD_MONTHS(d, -1); date literals: DATE '2026-10-01'.",
        "Month bucket: TRUNC(order_date, 'MM') or TO_CHAR(order_date, 'YYYY-MM'); year: "
        "EXTRACT(YEAR FROM order_date).",
        "Table aliases take no AS: FROM orders o (AS is only for column aliases).",
        "Unquoted names are stored in UPPERCASE; use \"double quotes\" only for names "
        "created in mixed case. Concatenate with a || b; NVL(x, y) replaces NULL.",
        "The empty string '' is NULL in Oracle: test with IS NULL, not = ''.",
        "Prefer half-open date ranges: d >= DATE '2026-10-01' AND d < DATE '2026-11-01'.",
    ],
    "sqlite": [
        "Limit rows with LIMIT n.",
        "Dates are stored as ISO text. Today: date('now'); month bucket: "
        "strftime('%Y-%m', order_date).",
        "Prefer half-open date ranges: d >= '2026-10-01' AND d < '2026-11-01'.",
    ],
}


def _driver_hint(message: str) -> str:
    """Add an actionable hint to common connection error messages."""
    lowered = message.lower()
    if "odbc driver" in lowered and ("can't open lib" in lowered or "not found" in lowered
                                     or "data source name" in lowered):
        return (" Hint: 'ODBC Driver 18 for SQL Server' is not installed (or the driver "
                "name in DATABASE_URL is wrong). See README, step 1.")
    if "dpi-1047" in lowered:
        return (" Hint: Oracle Instant Client was not found: install it (64-bit) and set "
                "ORACLE_CLIENT_LIB_DIR to its folder, or turn off ORACLE_THICK_MODE for "
                "Oracle 12.1+. See README, step 1.")
    if "dpy-3010" in lowered or "dpy-3015" in lowered:
        return (" Hint: this Oracle version needs thick mode: install Oracle Instant Client "
                "and set ORACLE_THICK_MODE=1 (and ORACLE_CLIENT_LIB_DIR). See README, step 1.")
    if "ora-01435" in lowered:
        return " Hint: the schema in ORACLE_SCHEMA does not exist (check its spelling)."
    if "ora-12514" in lowered or "ora-12505" in lowered or "dpy-6001" in lowered:
        return (" Hint: the listener doesn't know that database: check service_name in "
                "DATABASE_URL (e.g. ?service_name=ORCLPDB1).")
    if "access denied" in lowered or "login failed" in lowered or "ora-01017" in lowered:
        return " Hint: check the user name and password in DATABASE_URL."
    if "certificate" in lowered or "ssl" in lowered:
        return (" Hint: for SQL Server with a self-signed certificate add "
                "&TrustServerCertificate=yes to DATABASE_URL.")
    if any(s in lowered for s in ("can't connect", "cannot connect", "timed out", "timeout",
                                  "refused", "unknown host", "name or service", "network",
                                  "ora-12541", "ora-12170")):
        return " Hint: check the host, port and firewall, and that the database is running."
    return ""


class Database:
    """Owns the SQLAlchemy engine and runs every statement read-only with a timeout."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        url = settings.url
        backend = url.get_backend_name()
        connect_args: dict[str, Any] = {}
        if backend in ("mysql", "mariadb"):
            connect_args["connect_timeout"] = 15
        elif backend == "mssql":
            connect_args["timeout"] = 15  # pyodbc login timeout (seconds)
        engine_args: dict[str, Any] = {}
        if backend == "oracle" and url.get_driver_name() == "oracledb":
            connect_args["tcp_connect_timeout"] = 15
            if settings.oracle_thick_mode:
                engine_args["thick_mode"] = (
                    {"lib_dir": settings.oracle_client_lib_dir}
                    if settings.oracle_client_lib_dir else True
                )
        try:
            self.engine: Engine = sa.create_engine(
                url, pool_pre_ping=True, pool_recycle=1800, connect_args=connect_args,
                **engine_args,
            )
        except (NoSuchModuleError, ImportError) as exc:
            raise ConfigError(
                f"Database driver for '{url.drivername}' is not installed: {exc}. "
                "Run: pip install -r requirements.txt"
            ) from None
        except Exception as exc:  # driver errors, e.g. Oracle Instant Client not found
            message = str(getattr(exc, "orig", None) or exc)
            if url.password:
                message = message.replace(str(url.password), "***")
            raise ConfigError(
                f"Could not load the database driver: {message}.{_driver_hint(message)}"
            ) from None
        self.family = dialect_family(self.engine.dialect.name)
        self._timeout_warned = False
        self._known_tables: tuple[float, set[str]] | None = None
        self._default_schema: str | None = None
        self._lock = threading.Lock()
        self._read_only_warned = False
        # insert=True: run before SQLAlchemy's first-connect setup, so on Oracle the
        # default schema it caches is already the ORACLE_SCHEMA one.
        sa.event.listen(self.engine, "connect", self._on_connect, insert=True)

    # -- connection setup ---------------------------------------------------------------

    def _on_connect(self, dbapi_conn: Any, _record: Any) -> None:
        """Make each new session read-only where the database supports it."""
        if self.family == "oracle" and self.settings.oracle_schema:
            # Validated in Settings; a failure (unknown schema) fails the connection.
            cursor = dbapi_conn.cursor()
            try:
                cursor.execute(
                    f"ALTER SESSION SET CURRENT_SCHEMA = {self.settings.oracle_schema}"
                )
            finally:
                cursor.close()
        try:
            cursor = dbapi_conn.cursor()
            try:
                if self.family == "sqlite":
                    cursor.execute("PRAGMA query_only = ON")
                elif self.family == "mysql":
                    cursor.execute("SET SESSION TRANSACTION READ ONLY")
            finally:
                cursor.close()
        except Exception as exc:  # an extra layer only; the checks above still apply
            logger.warning("Could not make the session read-only: %s", exc)

    def flavor(self, conn: Connection) -> str:
        """mysql, mariadb, mssql, oracle or sqlite (needs a live connection to spot MariaDB)."""
        if self.family == "mysql":
            return "mariadb" if getattr(conn.dialect, "is_mariadb", False) else "mysql"
        return self.family

    def _apply_timeout(self, conn: Connection) -> None:
        """Set the per-statement timeout on this connection, in code (never user SQL)."""
        seconds = self.settings.query_timeout_seconds
        flavor = self.flavor(conn)
        try:
            if flavor == "mysql":
                conn.exec_driver_sql(f"SET SESSION max_execution_time = {int(seconds) * 1000}")
            elif flavor == "mariadb":
                conn.exec_driver_sql(f"SET SESSION max_statement_time = {int(seconds)}")
            elif flavor == "mssql":
                conn.connection.dbapi_connection.timeout = int(seconds)  # pyodbc query timeout
            elif flavor == "oracle":
                # python-oracledb: limit on each round trip to the database, in ms.
                conn.connection.dbapi_connection.call_timeout = int(seconds) * 1000
            elif flavor == "sqlite":
                deadline = time.monotonic() + seconds
                conn.connection.dbapi_connection.set_progress_handler(
                    lambda: 1 if time.monotonic() > deadline else 0, 10_000
                )
        except (DBAPIError, AttributeError) as exc:
            if not self._timeout_warned:
                logger.warning("Could not set the query timeout (%s): %s", flavor, exc)
                self._timeout_warned = True

    def _clear_timeout(self, conn: Connection) -> None:
        try:
            if self.family == "sqlite":
                conn.connection.dbapi_connection.set_progress_handler(None, 0)
            elif self.family == "oracle":
                conn.connection.dbapi_connection.call_timeout = 0
        except Exception:  # connection may already be invalidated
            pass

    def _begin_read_only(self, conn: Connection) -> None:
        """Oracle: make this transaction read-only. It must be the first statement of the
        transaction and lasts until the rollback in read_connection."""
        if self.family != "oracle":
            return
        try:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        except DBAPIError as exc:  # an extra layer only; the checks still apply
            conn.rollback()
            if not self._read_only_warned:
                logger.warning("Could not make the transaction read-only: %s", exc)
                self._read_only_warned = True

    @contextmanager
    def read_connection(self) -> Iterator[Connection]:
        """Yield a connection with the timeout applied; always roll back afterwards."""
        try:
            conn = self.engine.connect()
        except DBAPIError as exc:
            message = self.redact(str(exc.orig))
            raise DatabaseError(
                f"Could not connect to the database: {message}.{_driver_hint(message)}"
            ) from None
        except SQLAlchemyError as exc:
            raise DatabaseError(
                f"Could not connect to the database: {self.redact(str(exc))}"
            ) from None
        try:
            self._begin_read_only(conn)
            self._apply_timeout(conn)
            yield conn
        finally:
            self._clear_timeout(conn)
            try:
                conn.rollback()
            except Exception:  # broken connection: closing discards it anyway
                pass
            conn.close()

    # -- helpers ------------------------------------------------------------------------

    def redact(self, text: str) -> str:
        """Remove the database password from any text before it leaves the server."""
        password = self.settings.url.password
        if password:
            text = text.replace(str(password), "***")
        return text

    def describe_error(self, exc: Exception) -> str:
        """Turn a database exception into a friendly message including the DB's text."""
        orig = getattr(exc, "orig", None) or exc
        message = self.redact(str(orig)).strip()
        lowered = message.lower()
        codes = {str(a) for a in getattr(orig, "args", ())[:1]}
        timeout = (
            "interrupted" in lowered
            or "max_execution_time" in lowered
            or "max_statement_time" in lowered
            or "hyt00" in lowered
            or "query timeout expired" in lowered
            or "call timeout" in lowered  # python-oracledb DPY-4024 / DPI-1067
            or "ora-01013" in lowered
            or codes & {"3024", "1969"}
        )
        if timeout:
            return (
                f"The query was stopped after the {self.settings.query_timeout_seconds}s "
                f"time limit (QUERY_TIMEOUT_SECONDS). Add filters, aggregate, or narrow "
                f"the date range, then try again. Database message: {message}"
            )
        return (
            f"The database returned an error: {message}. Fix the SQL and try again "
            "(use describe_table to check table and column names)."
        )

    def default_schema(self, conn: Connection) -> str | None:
        if self._default_schema is None:
            self._default_schema = sa.inspect(conn).default_schema_name
        return self._default_schema

    def known_tables(self, conn: Connection) -> set[str]:
        """Lower-cased names of tables and views in the default schema (cached 5 min)."""
        with self._lock:
            cached = self._known_tables
            if cached and time.monotonic() - cached[0] < 300:
                return cached[1]
        insp = sa.inspect(conn)
        names = {n.lower() for n in insp.get_table_names()}
        names |= {n.lower() for n in insp.get_view_names()}
        with self._lock:
            self._known_tables = (time.monotonic(), names)
        return names


# --------------------------------------------------------------------------------------
# Query log
# --------------------------------------------------------------------------------------


class QueryLog:
    """Appends one JSON line per query to queries.log (never to stdout)."""

    _lock = threading.Lock()  # shared: several databases may log to the same file

    def __init__(self, path: Path, database: str | None = None) -> None:
        self.path = path
        self.database = database  # set in multi-database mode

    def write(
        self, sql: str, row_count: int, duration_ms: float, error: str | None = None
    ) -> None:
        entry: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        }
        if self.database:
            entry["database"] = self.database
        entry |= {
            "status": "error" if error else "ok",
            "row_count": row_count,
            "duration_ms": round(duration_ms, 1),
            "sql": sql,
            "error": error,
        }
        try:
            with self._lock, self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("Could not write to %s: %s", self.path, exc)


# --------------------------------------------------------------------------------------
# Tool logic (plain methods, so they are easy to test)
# --------------------------------------------------------------------------------------


class SqlService:
    """Implements the five tools on top of Database. Raises ToolError on failure."""

    def __init__(self, settings: Settings, db: Database | None = None,
                 name: str | None = None) -> None:
        self.settings = settings
        self.db = db or Database(settings)
        self.policy = TablePolicy(settings.allowed_tables)
        self.query_log = QueryLog(settings.query_log_path, database=name)

    # -- get_database_info --------------------------------------------------------------

    def get_database_info(self) -> dict[str, Any]:
        try:
            with self.db.read_connection() as conn:
                flavor = self.db.flavor(conn)
                if flavor in ("mysql", "mariadb"):
                    row = conn.exec_driver_sql(
                        "SELECT VERSION(), DATABASE(), CURRENT_DATE(), NOW()"
                    ).one()
                    version, database, today, now = row
                elif flavor == "mssql":
                    row = conn.exec_driver_sql(
                        "SELECT CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(128)), "
                        "DB_NAME(), CAST(GETDATE() AS date), SYSDATETIME(), @@VERSION"
                    ).one()
                    edition = str(row[4]).splitlines()[0].strip() if row[4] else ""
                    version = f"{row[0]} ({edition})" if edition else row[0]
                    database, today, now = row[1], row[2], row[3]
                elif flavor == "oracle":
                    row = conn.exec_driver_sql(
                        "SELECT SYS_CONTEXT('USERENV', 'DB_NAME'), "
                        "TO_CHAR(SYSDATE, 'YYYY-MM-DD'), "
                        "TO_CHAR(SYSDATE, 'YYYY-MM-DD\"T\"HH24:MI:SS') FROM DUAL"
                    ).one()
                    database, today, now = row
                    version = ".".join(
                        str(p) for p in (conn.dialect.server_version_info or ())
                    ) or None
                else:
                    row = conn.exec_driver_sql(
                        "SELECT sqlite_version(), date('now', 'localtime'), "
                        "datetime('now', 'localtime')"
                    ).one()
                    version, today, now = row
                    database = Path(self.settings.url.database or ":memory:").name
                default_schema = self.db.default_schema(conn)
        except DatabaseError as exc:
            raise ToolError(str(exc)) from None
        except SQLAlchemyError as exc:
            raise ToolError(self.db.describe_error(exc)) from None

        info: dict[str, Any] = {
            "dialect": flavor,
            "server_version": to_json_safe(version),
            "database": to_json_safe(database),
            "default_schema": default_schema,
            "current_date": to_json_safe(today),
            "current_datetime": to_json_safe(now),
            "max_rows": self.settings.max_rows,
            "query_timeout_seconds": self.settings.query_timeout_seconds,
            "read_only": True,
            "sql_tips": DIALECT_TIPS.get(flavor, []),
        }
        if self.policy.enabled:
            info["allowed_tables"] = self.policy.display
        return info

    # -- list_tables --------------------------------------------------------------------

    def _row_counts(self, conn: Connection, flavor: str, schema: str | None,
                    tables: list[str]) -> dict[str, int | None]:
        """Approximate row counts from catalog statistics (exact COUNT(*) on SQLite)."""
        counts: dict[str, int | None] = {}
        try:
            if flavor in ("mysql", "mariadb"):
                rows = conn.execute(
                    sa.text(
                        "SELECT TABLE_NAME, TABLE_ROWS FROM information_schema.TABLES "
                        "WHERE TABLE_SCHEMA = COALESCE(:schema, DATABASE())"
                    ),
                    {"schema": schema},
                )
                counts = {r[0].lower(): r[1] for r in rows}
            elif flavor == "mssql":
                rows = conn.execute(
                    sa.text(
                        "SELECT o.name, SUM(p.rows) FROM sys.objects o "
                        "JOIN sys.schemas s ON s.schema_id = o.schema_id "
                        "JOIN sys.partitions p ON p.object_id = o.object_id "
                        "AND p.index_id IN (0, 1) "
                        "WHERE o.type = 'U' AND s.name = :schema GROUP BY o.name"
                    ),
                    {"schema": schema or self.db.default_schema(conn) or "dbo"},
                )
                counts = {r[0].lower(): r[1] for r in rows}
            elif flavor == "oracle":
                owner = schema or self.db.default_schema(conn) or ""
                rows = conn.execute(
                    sa.text(
                        "SELECT table_name, num_rows FROM all_tables WHERE owner = :owner"
                    ),
                    {"owner": conn.dialect.denormalize_name(owner)},
                )
                counts = {r[0].lower(): r[1] for r in rows}
            elif flavor == "sqlite":
                prep = conn.dialect.identifier_preparer
                for name in tables:
                    target = prep.quote(name)
                    if schema:
                        target = f"{prep.quote_schema(schema)}.{target}"
                    counts[name.lower()] = conn.exec_driver_sql(
                        f"SELECT COUNT(*) FROM {target}"
                    ).scalar()
        except SQLAlchemyError as exc:
            logger.info("Row counts unavailable: %s", exc)
            conn.rollback()
        return {k: (int(v) if v is not None else None) for k, v in counts.items()}

    def list_tables(self, schema: str | None = None) -> dict[str, Any]:
        schema = schema.strip() if schema and schema.strip() else None
        try:
            with self.db.read_connection() as conn:
                flavor = self.db.flavor(conn)
                default_schema = self.db.default_schema(conn)
                insp = sa.inspect(conn)
                tables = sorted(insp.get_table_names(schema=schema))
                views = sorted(insp.get_view_names(schema=schema))
                visible_tables = [
                    t for t in tables if self.policy.allows(schema, t, default_schema)
                ]
                visible_views = [
                    v for v in views if self.policy.allows(schema, v, default_schema)
                ]
                counts = self._row_counts(conn, flavor, schema, visible_tables)
        except DatabaseError as exc:
            raise ToolError(str(exc)) from None
        except SQLAlchemyError as exc:
            raise ToolError(self.db.describe_error(exc)) from None

        items = [
            {"name": t, "type": "table", "approx_rows": counts.get(t.lower())}
            for t in visible_tables
        ] + [{"name": v, "type": "view", "approx_rows": None} for v in visible_views]
        result: dict[str, Any] = {
            "schema": schema or default_schema,
            "tables": items,
            "count": len(items),
        }
        if flavor in ("mysql", "mariadb", "mssql", "oracle"):
            result["note"] = "approx_rows comes from catalog statistics and may be stale."
        return result

    # -- describe_table -----------------------------------------------------------------

    def describe_table(self, table: str, schema: str | None = None) -> dict[str, Any]:
        table = (table or "").strip()
        schema = schema.strip() if schema and schema.strip() else None
        if not table:
            raise ToolError("Please give a table name. Use list_tables to see them.")
        if "." in table and schema is None:
            schema, table = table.rsplit(".", 1)
        table = table.strip("`\"[]")
        try:
            with self.db.read_connection() as conn:
                default_schema = self.db.default_schema(conn)
                insp = sa.inspect(conn)
                all_names = insp.get_table_names(schema=schema) + insp.get_view_names(
                    schema=schema
                )
                visible = [n for n in all_names
                           if self.policy.allows(schema, n, default_schema)]
                # Resolve the name case-insensitively against what the user may see.
                actual = next((n for n in visible if n == table), None) or next(
                    (n for n in visible if n.lower() == table.lower()), None
                )
                if actual is None:
                    close = difflib.get_close_matches(table, visible, n=5, cutoff=0.5)
                    hint = f" Did you mean: {', '.join(close)}?" if close else ""
                    raise ToolError(
                        f"Table '{table}' was not found (or is not available).{hint} "
                        "Use list_tables to see the available tables."
                    )
                columns = []
                for col in insp.get_columns(actual, schema=schema):
                    try:
                        type_name = col["type"].compile(dialect=conn.dialect)
                    except Exception:
                        type_name = str(col["type"])
                    columns.append(
                        {
                            "name": col["name"],
                            "type": type_name,
                            "nullable": bool(col.get("nullable", True)),
                            "default": to_json_safe(col.get("default")),
                        }
                    )
                try:
                    pk = insp.get_pk_constraint(actual, schema=schema) or {}
                except (SQLAlchemyError, NotImplementedError):
                    pk = {}
                try:
                    fks = insp.get_foreign_keys(actual, schema=schema)
                except (SQLAlchemyError, NotImplementedError):
                    fks = []
                foreign_keys = [
                    {
                        "columns": fk["constrained_columns"],
                        "references_table": (
                            f"{fk['referred_schema']}.{fk['referred_table']}"
                            if fk.get("referred_schema") else fk["referred_table"]
                        ),
                        "references_columns": fk["referred_columns"],
                    }
                    for fk in fks
                    if self.policy.allows(fk.get("referred_schema"), fk["referred_table"],
                                          default_schema)
                ]
                sample_rows: list[dict[str, Any]] = []
                sample_error = None
                try:
                    stmt = (
                        sa.select(sa.literal_column("*"))
                        .select_from(sa.table(actual, schema=schema))
                        .limit(3)
                    )
                    result = conn.execute(stmt)
                    keys = list(result.keys())
                    sample_rows = [
                        {k: to_json_safe(v) for k, v in zip(keys, row)}
                        for row in result.fetchmany(3)
                    ]
                    result.close()
                except SQLAlchemyError as exc:
                    sample_error = self.db.describe_error(exc)
        except DatabaseError as exc:
            raise ToolError(str(exc)) from None
        except SQLAlchemyError as exc:
            raise ToolError(self.db.describe_error(exc)) from None

        result_dict: dict[str, Any] = {
            "table": actual,
            "schema": schema or default_schema,
            "columns": columns,
            "primary_key": pk.get("constrained_columns") or [],
            "foreign_keys": foreign_keys,
            "sample_rows": sample_rows,
        }
        if sample_error:
            result_dict["sample_error"] = sample_error
        return result_dict

    # -- run_query ----------------------------------------------------------------------

    def run_query(self, sql: str) -> dict[str, Any]:
        started = time.perf_counter()

        def elapsed_ms() -> float:
            return (time.perf_counter() - started) * 1000

        try:
            to_run, streams = prepare_query(sql, self.db.family)
        except UnsafeQueryError as exc:
            self.query_log.write(sql, 0, elapsed_ms(), f"rejected: {exc}")
            raise ToolError(f"Query rejected: {exc}") from None

        row_count = 0
        try:
            with self.db.read_connection() as conn:
                if self.policy.enabled:
                    default_schema = self.db.default_schema(conn)
                    known = self.db.known_tables(conn)
                    for tokens in streams:
                        check_table_access(tokens, self.policy, default_schema, known)
                options: dict[str, Any] = {"no_parameters": True}  # pass SQL verbatim
                if self.db.family == "mysql":
                    options["stream_results"] = True  # don't buffer the whole result
                result = conn.exec_driver_sql(to_run, execution_options=options)
                if not result.returns_rows:
                    result.close()
                    raise UnsafeQueryError("The statement did not return rows.")
                columns = list(result.keys())
                fetched = result.fetchmany(self.settings.max_rows + 1)
                result.close()
        except UnsafeQueryError as exc:
            self.query_log.write(sql, 0, elapsed_ms(), f"rejected: {exc}")
            raise ToolError(f"Query rejected: {exc}") from None
        except DatabaseError as exc:
            self.query_log.write(sql, 0, elapsed_ms(), str(exc))
            raise ToolError(str(exc)) from None
        except SQLAlchemyError as exc:
            message = self.db.describe_error(exc)
            if "time limit" not in message:
                message += wrong_dialect_hint(streams[0], self.db.family)
            self.query_log.write(sql, 0, elapsed_ms(), message)
            raise ToolError(message) from None

        truncated = len(fetched) > self.settings.max_rows
        rows = [[to_json_safe(v) for v in row] for row in fetched[: self.settings.max_rows]]
        row_count = len(rows)
        duration = elapsed_ms()
        self.query_log.write(sql, row_count, duration)
        response: dict[str, Any] = {
            "columns": columns,
            "rows": rows,
            "row_count": row_count,
            "truncated": truncated,
            "execution_ms": round(duration, 1),
        }
        if truncated:
            response["note"] = (
                f"Only the first {self.settings.max_rows} rows are shown (MAX_ROWS). "
                "Aggregate or filter the query to see everything that matters."
            )
        return response

    # -- get_business_notes -------------------------------------------------------------

    def get_business_notes(self) -> str:
        path = self.settings.business_notes_path
        try:
            text = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return (
                f"No business notes file found ({path.name}). Ask the user how they "
                "define metrics such as revenue before answering business questions."
            )
        except OSError as exc:
            raise ToolError(f"Could not read {path.name}: {exc}") from None
        return text or f"{path.name} is empty."


# --------------------------------------------------------------------------------------
# MCP server
# --------------------------------------------------------------------------------------

_READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


def create_server(settings: Settings, service: SqlService | None = None) -> MCPServer:
    """Build the MCP server with its five read-only tools."""
    service = service or SqlService(settings)
    allow_note = (
        f" Only these tables are available: {service.policy.display}."
        if service.policy.enabled else ""
    )
    instructions = (
        f"Read-only SQL access to the '{settings.server_name}' database.{allow_note}\n"
        "Workflow: 1) call get_database_info first and write SQL in the dialect it "
        "reports; 2) call get_business_notes for the user's metric definitions (e.g. "
        "what counts as revenue) and follow them; 3) use list_tables and describe_table "
        "to find the right tables and columns; 4) run_query with a single SELECT. "
        f"Results are capped at {settings.max_rows} rows, so aggregate in SQL. "
        "When answering, state the definitions and date range you used."
    )
    mcp = MCPServer(settings.server_name, instructions=instructions)

    @mcp.tool(annotations=_READ_ONLY)
    def get_database_info() -> dict[str, Any]:
        """CALL THIS FIRST, before writing any SQL.

        Returns the SQL dialect (mysql, mariadb, mssql, oracle or sqlite), the server version,
        the database name, the default schema, today's date on the database server, the
        row limit and timeout, and dialect-specific SQL tips. Write every query in the
        reported dialect: e.g. SQL Server uses SELECT TOP (10) and GETDATE()/DATEADD,
        MySQL/MariaDB use LIMIT 10 and CURDATE()/DATE_SUB, and Oracle uses
        FETCH FIRST 10 ROWS ONLY, SYSDATE and FROM DUAL. Use current_date to
        resolve relative periods such as "last month".
        """
        return service.get_database_info()

    @mcp.tool(annotations=_READ_ONLY)
    def list_tables(
        schema: Annotated[
            str | None,
            Field(description="Optional schema to list (e.g. 'dbo' on SQL Server, "
                              "another database name on MySQL, or the owning user on "
                              "Oracle). Omit for the default."),
        ] = None,
    ) -> dict[str, Any]:
        """List the tables and views you can query, with approximate row counts.

        Call this after get_database_info to discover what data exists. Row counts come
        from catalog statistics where that is cheap, so treat them as estimates (null
        when unknown). Then use describe_table on the tables that look relevant.
        """
        return service.list_tables(schema)

    @mcp.tool(annotations=_READ_ONLY)
    def describe_table(
        table: Annotated[str, Field(description="Table or view name, as shown by "
                                                "list_tables.")],
        schema: Annotated[
            str | None, Field(description="Optional schema; omit for the default.")
        ] = None,
    ) -> dict[str, Any]:
        """Describe one table: columns (type, nullable), primary key, foreign keys and 3
        sample rows.

        Use it before writing a query so you use real column names and understand the
        values (e.g. which status values exist, how dates are stored). Foreign keys show
        how to JOIN tables.
        """
        return service.describe_table(table, schema)

    @mcp.tool(annotations=_READ_ONLY)
    def run_query(
        sql: Annotated[
            str,
            Field(description="One read-only SELECT statement (WITH ... SELECT is "
                              "fine), in the dialect reported by get_database_info."),
        ],
    ) -> dict[str, Any]:
        """Run one read-only SQL query and return its rows.

        Returns {columns, rows, row_count, truncated, execution_ms}. Only a single
        SELECT (optionally starting with WITH) is accepted; INSERT/UPDATE/DELETE, DDL,
        SET, EXEC, SELECT ... INTO and multiple statements are rejected. Results are
        capped at max_rows (see get_database_info): if truncated is true, aggregate or
        filter instead of paging through raw rows. Prefer GROUP BY / SUM / COUNT in SQL
        over fetching detail rows. Follow get_business_notes definitions (for example,
        excluding cancelled orders from revenue). If the query fails, the error message
        contains the database's own text: fix the SQL and try again.
        """
        return service.run_query(sql)

    @mcp.tool(annotations=_READ_ONLY)
    def get_business_notes() -> str:
        """Return the user's business definitions and conventions (business_notes.md).

        Call this before answering business questions such as revenue, top customers or
        order counts. The notes say how metrics are defined (e.g. "revenue =
        orders.total_amount, excluding cancelled orders"), which date column to use and
        how to present results. Follow them over your own assumptions.
        """
        return service.get_business_notes()

    return mcp


# --------------------------------------------------------------------------------------
# Multi-database mode
# --------------------------------------------------------------------------------------


class MultiService:
    """Several SqlServices, picked by name (the `database` argument of every tool)."""

    def __init__(self, entries: Sequence[DatabaseEntry],
                 services: dict[str, SqlService] | None = None) -> None:
        if not entries:
            raise ConfigError("Multi-database mode needs at least one DB_<NAME>_URL.")
        self.entries = {e.name: e for e in entries}
        self.services = services or {
            e.name: SqlService(e.settings, name=e.name) for e in entries
        }

    @property
    def names(self) -> list[str]:
        return list(self.entries)

    def get(self, database: str | None) -> SqlService:
        name = (database or "").strip().lower()
        if name in self.services:
            return self.services[name]
        if not name and len(self.services) == 1:
            return next(iter(self.services.values()))
        hint = difflib.get_close_matches(name, self.names, n=1)
        did_you_mean = f" Did you mean '{hint[0]}'?" if hint else ""
        raise ToolError(
            f"Unknown database '{database}'.{did_you_mean} Available databases: "
            f"{', '.join(self.names)} (see list_databases)."
        )

    def list_databases(self) -> dict[str, Any]:
        items = []
        for entry in self.entries.values():
            item: dict[str, Any] = {
                "name": entry.name,
                "dialect": entry.settings.url.get_backend_name(),
            }
            if entry.description:
                item["description"] = entry.description
            policy = self.services[entry.name].policy
            if policy.enabled:
                item["allowed_tables"] = policy.display
            items.append(item)
        return {
            "databases": items,
            "note": "Pass the name as `database` to the other tools. Each database has "
                    "its own SQL dialect, tables and business notes. A query runs on one "
                    "database only: to compare databases, query each and combine the "
                    "results yourself.",
        }


_DATABASE_ARG = Field(
    description="Name of the database to use, from list_databases (e.g. 'erp')."
)


def create_multi_server(settings: Settings, multi: MultiService) -> MCPServer:
    """Build the MCP server for several databases: list_databases plus the five tools,
    each with a `database` argument."""
    lines = []
    for entry in multi.entries.values():
        about = f": {entry.description}" if entry.description else ""
        lines.append(f"- {entry.name} ({entry.settings.url.get_backend_name()}){about}")
    instructions = (
        f"Read-only SQL access to several databases ('{settings.server_name}'):\n"
        + "\n".join(lines) + "\n"
        "Every tool takes `database`, one of the names above. Workflow per database: "
        "1) get_database_info and write SQL in the dialect it reports (they differ "
        "between databases); 2) get_business_notes for that database's metric "
        "definitions; 3) list_tables and describe_table; 4) run_query with a single "
        "SELECT. A query cannot join tables from two databases: query each one and "
        f"combine the results. Results are capped at {settings.max_rows} rows, so "
        "aggregate in SQL. When answering, say which database, definitions and date "
        "range you used."
    )
    mcp = MCPServer(settings.server_name, instructions=instructions)

    @mcp.tool(annotations=_READ_ONLY)
    def list_databases() -> dict[str, Any]:
        """List the databases this server can query: name, SQL dialect, description.

        Use the name as the `database` argument of every other tool. Pick the database
        whose description matches the question; if unsure, look at each one's tables.
        """
        return multi.list_databases()

    @mcp.tool(annotations=_READ_ONLY)
    def get_database_info(
        database: Annotated[str, _DATABASE_ARG],
    ) -> dict[str, Any]:
        """CALL THIS FIRST for each database you use, before writing SQL for it.

        Returns the SQL dialect (mysql, mariadb, mssql, oracle or sqlite), server
        version, database name, default schema, today's date on that server, row limit,
        timeout and dialect-specific SQL tips. Write every query in that database's
        dialect: SQL Server uses SELECT TOP (10) and GETDATE(), MySQL/MariaDB use
        LIMIT 10 and CURDATE(), Oracle uses FETCH FIRST 10 ROWS ONLY, SYSDATE and
        FROM DUAL.
        """
        return multi.get(database).get_database_info()

    @mcp.tool(annotations=_READ_ONLY)
    def list_tables(
        database: Annotated[str, _DATABASE_ARG],
        schema: Annotated[
            str | None,
            Field(description="Optional schema to list (e.g. 'dbo' on SQL Server, "
                              "another database name on MySQL, or the owning user on "
                              "Oracle). Omit for the default."),
        ] = None,
    ) -> dict[str, Any]:
        """List the tables and views of one database, with approximate row counts.

        Row counts are estimates (null when unknown). Then use describe_table on the
        tables that look relevant.
        """
        return multi.get(database).list_tables(schema)

    @mcp.tool(annotations=_READ_ONLY)
    def describe_table(
        database: Annotated[str, _DATABASE_ARG],
        table: Annotated[str, Field(description="Table or view name, as shown by "
                                                "list_tables.")],
        schema: Annotated[
            str | None, Field(description="Optional schema; omit for the default.")
        ] = None,
    ) -> dict[str, Any]:
        """Describe one table: columns (type, nullable), primary key, foreign keys and 3
        sample rows.

        Use it before writing a query so you use real column names and understand the
        values. Foreign keys show how to JOIN tables within the same database.
        """
        return multi.get(database).describe_table(table, schema)

    @mcp.tool(annotations=_READ_ONLY)
    def run_query(
        database: Annotated[str, _DATABASE_ARG],
        sql: Annotated[
            str,
            Field(description="One read-only SELECT statement (WITH ... SELECT is "
                              "fine), in the dialect of this database."),
        ],
    ) -> dict[str, Any]:
        """Run one read-only SQL query on one database and return its rows.

        Returns {columns, rows, row_count, truncated, execution_ms}. Only a single
        SELECT (optionally starting with WITH) is accepted; INSERT/UPDATE/DELETE, DDL,
        SET, EXEC, SELECT ... INTO and multiple statements are rejected. Results are
        capped at max_rows: if truncated is true, aggregate or filter. Prefer GROUP BY /
        SUM / COUNT in SQL. Follow that database's business notes. If the query fails,
        the error contains the database's own text: fix the SQL and try again.
        """
        return multi.get(database).run_query(sql)

    @mcp.tool(annotations=_READ_ONLY)
    def get_business_notes(
        database: Annotated[str, _DATABASE_ARG],
    ) -> str:
        """Return the user's business definitions for one database.

        Call this before answering business questions such as revenue, top customers or
        order counts. The notes say how metrics are defined, which date column to use
        and how to present results. Follow them over your own assumptions.
        """
        return multi.get(database).get_business_notes()

    return mcp


@dataclass(frozen=True)
class ServerSetup:
    """What main() needs: the server plus the shared settings."""

    server: MCPServer
    settings: Settings  # shared settings (token, host, port, limits)
    summary: str  # for the startup log line; never contains passwords


def create_server_from_env(env: dict[str, str] | None = None) -> ServerSetup:
    """Single-database mode (DATABASE_URL) or multi-database mode (DB_<NAME>_URL)."""
    entries = databases_from_env(env)
    if entries:
        settings = entries[0].settings
        summary = "; ".join(_describe_database(e.name, e.settings) for e in entries)
        return ServerSetup(create_multi_server(settings, MultiService(entries)), settings,
                           f"{len(entries)} databases: {summary}")
    settings = Settings.from_env(env)
    return ServerSetup(create_server(settings), settings, _describe_database(None, settings))


def _describe_database(name: str | None, settings: Settings) -> str:
    """One database for the startup log: masked URL and allowed tables."""
    label = f"{name}=" if name else ""
    tables = ",".join(settings.allowed_tables) or "all"
    return f"{label}{settings.safe_url} (allowed_tables={tables})"


# --------------------------------------------------------------------------------------
# HTTP mode: bearer-token authentication and /health
# --------------------------------------------------------------------------------------

MIN_TOKEN_LENGTH = 32
MCP_PATH = "/mcp"
HEALTH_PATH = "/health"

auth_logger = logging.getLogger("sql_mcp.auth")


def check_auth_token(token: str | None) -> str:
    """Return the token if it is usable for HTTP mode, else raise ConfigError."""
    if not token:
        raise ConfigError(
            "MCP_AUTH_TOKEN is not set. HTTP mode requires a bearer token: generate one "
            "with `python generate_token.py` and set MCP_AUTH_TOKEN to it."
        )
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(
            f"MCP_AUTH_TOKEN is too short ({len(token)} characters; at least "
            f"{MIN_TOKEN_LENGTH} are required). Generate one with `python generate_token.py`."
        )
    return token


def _digest(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


class BearerAuthMiddleware:
    """ASGI middleware that guards every HTTP request with a static bearer token.

    - GET /health answers {"status": "ok"} without authentication and without touching
      the database, so hosting platforms can probe it.
    - Every other request needs exactly one `Authorization: Bearer <token>` header.
      Tokens are compared in constant time (hmac.compare_digest over SHA-256 digests, so
      not even the token length leaks). Failures get 401 and are logged with the client
      IP and time, never the token.
    """

    def __init__(self, app: Any, token: str, *, require_https: bool = False) -> None:
        self.app = app
        self._expected = _digest(check_auth_token(token).encode("utf-8"))
        # cPanel mode: refuse plain-HTTP requests (GET /health excepted).
        self.require_https = require_https

    def token_ok(self, provided: str | None) -> bool:
        """Constant-time check of a presented token."""
        candidate = _digest((provided or "").encode("utf-8"))
        return hmac.compare_digest(candidate, self._expected) and bool(provided)

    @staticmethod
    def _header_values(scope: dict[str, Any], name: bytes) -> list[str]:
        return [v.decode("latin-1") for k, v in scope.get("headers", []) if k.lower() == name]

    def _check(self, scope: dict[str, Any]) -> str | None:
        """Return None if authorised, else a short reason (never containing the token)."""
        values = self._header_values(scope, b"authorization")
        if not values:
            return "missing Authorization header"
        if len(values) > 1:
            return "multiple Authorization headers"
        scheme, _, token = values[0].strip().partition(" ")
        if scheme.lower() != "bearer":
            return "Authorization scheme is not Bearer"
        token = token.strip()
        if self.token_ok(token):
            return None
        return "invalid token" + self._mistake_hint(token)

    @staticmethod
    def _mistake_hint(token: str) -> str:
        """Describe common copy-paste mistakes without revealing the token itself.

        Only facts about the *presented* value are logged (its length, a doubled
        'Bearer' prefix, quotes, spaces), never its characters or the expected token.
        """
        hints = [f"presented token is {len(token)} characters"]
        if token.lower().startswith("bearer"):
            hints.append("'Bearer' appears twice (with Sign-in method 'API key', "
                         "paste only the token)")
        if token[:1] in "\"'" and token[:1] and token[-1:] == token[:1]:
            hints.append("token is wrapped in quotes")
        elif " " in token:
            hints.append("token contains a space")
        return " (" + "; ".join(hints) + ")"

    def _log_rejection(self, scope: dict[str, Any], reason: str) -> None:
        client = scope.get("client") or ("unknown", 0)
        forwarded = self._header_values(scope, b"x-forwarded-for")
        auth_logger.warning(
            "Rejected unauthenticated request: time=%s ip=%s%s method=%s path=%s reason=%s",
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            client[0],
            f" x_forwarded_for={forwarded[0][:200]!r}" if forwarded else "",
            scope.get("method", scope["type"].upper()),
            scope.get("path", "")[:200],
            reason,
        )

    @staticmethod
    async def _send_json(send: Any, status: int, body: dict[str, Any],
                         headers: Sequence[tuple[bytes, bytes]] = ()) -> None:
        payload = json.dumps(body).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                (b"cache-control", b"no-store"),
                *headers,
            ],
        })
        await send({"type": "http.response.body", "body": payload})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):  # lifespan events
            await self.app(scope, receive, send)
            return
        if (scope["type"] == "http" and scope.get("path") == HEALTH_PATH
                and scope.get("method") == "GET"):
            await self._send_json(send, 200, {"status": "ok"})
            return
        if self.require_https and scope.get("scheme") not in ("https", "wss"):
            # Refuse rather than redirect: a redirect would let a client configured with
            # http:// keep working, sending the token unencrypted on every request.
            self._log_rejection(scope, "plain HTTP (the URL must start with https://)")
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await self._send_json(
                send, 403,
                {"error": "https_required",
                 "message": "Use https:// for this server. Plain http:// is refused so "
                            "the token is never sent unencrypted. If this request carried "
                            "your token, treat it as exposed and make a new one."},
            )
            return
        reason = self._check(scope)
        if reason is None:
            await self.app(scope, receive, send)
            return
        self._log_rejection(scope, reason)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await self._send_json(
            send, 401,
            {"error": "unauthorized",
             "message": "Send the header 'Authorization: Bearer <token>'."},
            headers=[(b"www-authenticate", b'Bearer realm="mcp"')],
        )


def build_http_app(server: MCPServer, settings: Settings, *,
                   stateless: bool = False) -> BearerAuthMiddleware:
    """The streamable-HTTP MCP app (endpoint /mcp) wrapped in bearer-token auth.

    stateless=True (used under Passenger) keeps no MCP sessions in memory and answers
    each POST with plain JSON instead of an event stream: Passenger may run several
    processes, stop idle ones at any time, and buffers responses.

    The SDK's DNS-rebinding protection (which it switches on when HOST is 127.0.0.1) is
    turned off on purpose: it only accepts `Host: localhost`, so it would answer 421 to
    every request arriving through a reverse proxy or tunnel (Caddy, Cloudflare Tunnel)
    that forwards the public host name. Its job, stopping a web page from reaching an
    unauthenticated local server, is done here by the bearer token, which such a page
    cannot supply.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    inner = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=stateless,
        stateless_http=stateless,
        host=settings.host,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return BearerAuthMiddleware(inner, check_auth_token(settings.auth_token))


def http_server_config(app: Any, settings: Settings) -> Any:
    """uvicorn settings for HTTP mode (shared by run_http and the tests).

    - log_config=None: uvicorn logs through `logging`, i.e. to stderr.
    - server_header=False: no "server: uvicorn" banner.
    - Forwarded headers (X-Forwarded-For) are trusted only from FORWARDED_ALLOW_IPS
      (uvicorn's default: 127.0.0.1), so behind a reverse proxy on the same machine
      the logged client IP is the real one, and remote clients can't spoof it.
    """
    import uvicorn

    return uvicorn.Config(app, host=settings.host, port=settings.port, log_config=None,
                          server_header=False, lifespan="on")


def run_http(server: MCPServer, settings: Settings) -> None:
    """Serve the authenticated HTTP app with uvicorn (logs go to stderr via logging)."""
    import uvicorn

    app = build_http_app(server, settings)
    shown_host = "localhost" if settings.host in ("0.0.0.0", "::") else settings.host
    logger.info(
        "HTTP mode: listening on %s:%d; MCP endpoint http://%s:%d%s (requires "
        "'Authorization: Bearer <MCP_AUTH_TOKEN>'); health check GET %s",
        settings.host, settings.port, shown_host, settings.port, MCP_PATH, HEALTH_PATH,
    )
    if settings.host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "Listening on all interfaces. Expose it to the internet only behind HTTPS "
            "(TLS-terminating proxy or hosting platform): the bearer token is sent in "
            "every request and must not travel over plain HTTP."
        )
    uvicorn.Server(http_server_config(app, settings)).run()


# --------------------------------------------------------------------------------------
# WSGI mode for cPanel "Setup Python App" (Phusion Passenger)
# --------------------------------------------------------------------------------------


class LifespanOnFirstRequest:
    """Run the wrapped ASGI app's lifespan startup before its first request.

    WSGI servers such as Passenger never send ASGI lifespan events, but the MCP session
    manager only works after its lifespan has started. The lifespan task then lives for
    the rest of the process.
    """

    def __init__(self, app: Any) -> None:
        self.app = app
        self._ready: Any = None  # asyncio.Future, created on the event loop
        self._task: Any = None  # keeps a reference so the task isn't garbage-collected

    async def _run_lifespan(self) -> None:
        import asyncio

        ready = self._ready
        events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        events.put_nowait({"type": "lifespan.startup"})

        async def receive() -> dict[str, Any]:
            return await events.get()  # after startup: wait (shutdown never comes)

        async def send(message: dict[str, Any]) -> None:
            if ready.done():
                return
            if message["type"] == "lifespan.startup.complete":
                ready.set_result(None)
            elif message["type"] == "lifespan.startup.failed":
                ready.set_exception(RuntimeError(message.get("message") or "startup failed"))

        try:
            await self.app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}},
                           receive, send)
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            logger.exception("ASGI lifespan failed")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        import asyncio

        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if self._ready is None:
            self._ready = asyncio.get_running_loop().create_future()
            self._task = asyncio.ensure_future(self._run_lifespan())
        await asyncio.shield(self._ready)
        await self.app(scope, receive, send)


def _config_error_app(message: str) -> Callable[..., Any]:
    """A WSGI app that answers 503 to everything: the real error is in the log only."""

    def app(environ: dict[str, Any], start_response: Callable[..., Any]) -> list[bytes]:
        body = json.dumps({
            "error": "server_misconfigured",
            "message": "The MCP server is not configured correctly. Check the "
                       "application's stderr log on the host.",
        }).encode("utf-8")
        start_response("503 Service Unavailable", [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
        ])
        return [body]

    logger.error("Configuration error: %s", message)
    return app


def create_wsgi_app(env_file: Path | None = None) -> Callable[..., Any]:
    """The authenticated HTTP app as a WSGI callable, for Passenger (passenger_wsgi.py).

    Configuration errors never raise here (Passenger would show its own error page): the
    app answers 503 and the reason goes to the log.
    """
    load_dotenv(env_file or BASE_DIR / ".env")  # real environment variables win
    configure_logging()
    try:
        from a2wsgi import ASGIMiddleware
    except ImportError:
        return _config_error_app("a2wsgi is not installed. Run: pip install -r requirements.txt")
    try:
        setup = create_server_from_env()
        settings = setup.settings
        check_auth_token(settings.auth_token)
        app = build_http_app(setup.server, settings, stateless=True)
    except ConfigError as exc:
        return _config_error_app(str(exc))
    app.app = LifespanOnFirstRequest(app.app)  # inside the auth check
    app.require_https = os.environ.get("REQUIRE_HTTPS", "1").strip().lower() not in (
        "0", "false", "no", "off")
    logger.info(
        "WSGI mode: '%s' for %s (max_rows=%d, timeout=%ds); MCP endpoint %s, health "
        "check GET %s%s",
        settings.server_name, setup.summary, settings.max_rows,
        settings.query_timeout_seconds, MCP_PATH, HEALTH_PATH,
        "; plain http:// is refused" if app.require_https else "",
    )
    asgi_as_wsgi = ASGIMiddleware(app)

    def application(environ: dict[str, Any], start_response: Callable[..., Any]) -> Any:
        # Web servers report HTTPS in different ways; make wsgi.url_scheme reliable.
        if (environ.get("HTTPS", "").lower() in ("on", "1", "yes")
                or environ.get("REQUEST_SCHEME", "").lower() == "https"):
            environ["wsgi.url_scheme"] = "https"
        return asgi_as_wsgi(environ, start_response)

    return application


# --------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------


def configure_logging() -> None:
    """Send all diagnostic logging to stderr: stdout carries the MCP stdio protocol."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, load configuration and run the server."""
    parser = argparse.ArgumentParser(description="Read-only SQL MCP server.")
    parser.add_argument(
        "--http",
        action="store_true",
        help="Serve streamable HTTP on HOST:PORT instead of stdio.",
    )
    args = parser.parse_args(argv)

    load_dotenv(BASE_DIR / ".env")  # real environment variables take precedence
    configure_logging()
    try:
        setup = create_server_from_env()
        settings, server = setup.settings, setup.server
        if args.http:
            check_auth_token(settings.auth_token)  # refuse to start without a token
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    logger.info(
        "Starting '%s' for %s (max_rows=%d, timeout=%ds)",
        settings.server_name,
        setup.summary,
        settings.max_rows,
        settings.query_timeout_seconds,
    )
    if args.http:
        run_http(server, settings)
    else:
        server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
