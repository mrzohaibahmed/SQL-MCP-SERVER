# Read-only SQL MCP server

This MCP server lets Claude query your MySQL, MariaDB, Microsoft SQL Server and Oracle databases. It
only reads: Claude can look at the schema and run `SELECT` queries, and nothing else.
SQLite is supported too, so you can try everything locally against a bundled sample
database.

Built with the official MCP Python SDK v2 (`MCPServer`), SQLAlchemy 2, PyMySQL, pyodbc and
python-oracledb.

## Tools

| Tool | What it does |
|---|---|
| `get_database_info` | Dialect (mysql / mariadb / mssql / oracle / sqlite), server version, database name, today's date and SQL tips for that dialect. Claude is told to call it **first**. |
| `list_tables(schema?)` | Tables and views, with approximate row counts. |
| `describe_table(table, schema?)` | Columns (type, nullable), primary key, foreign keys and 3 sample rows. |
| `run_query(sql)` | Runs one read-only query and returns `{columns, rows, row_count, truncated, execution_ms}`. |
| `get_business_notes` | Returns `business_notes.md`, your own definitions (e.g. what "revenue" means). |
| `list_databases` | Only in multi-database mode (see "Several databases on one server"): the databases this server can query. The other tools then take a `database` argument. |

## Project files

| File | Purpose |
|---|---|
| `server.py` | The MCP server |
| `requirements.txt` | Python dependencies |
| `.env.example` | Configuration template (copy to `.env`) |
| `business_notes.md` | Your business definitions (template with examples, so edit it) |
| `create_sample_db.py` | Builds `sample_sales.db` (SQLite) for local testing |
| `smoke_test.py` | Starts the server over stdio, lists tools and calls `get_database_info` |
| `generate_token.py` | Prints a strong random bearer token for HTTP mode (`MCP_AUTH_TOKEN`) |
| `check_endpoint.py` | Checks a running HTTP server from outside (health, 401s, tools list) |
| `tunnel.ps1` | Windows: temporary public HTTPS URL via a Cloudflare quick tunnel (section 9) |
| `passenger_wsgi.py` | Entry point for cPanel "Setup Python App" hosting (section 8, option D) |
| `ORACLE_ERP_SETUP.md` | Step-by-step guide: one server in the office for the Oracle ERP and the Namecheap databases, published with a Cloudflare Tunnel |
| `erp_service.ps1` | Windows: runs the server in the background at every boot and restarts it if it stops |
| `oracle_readonly_user.sql` | For the DBA: read-only Oracle user, resource limits and grants |
| `tests/test_server.py` | pytest suite |

---

## 1. Installation

You need Python 3.11 or newer.

**Windows (PowerShell)**

```powershell
cd "C:\Zohaib Ahmed\MCP Server"
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install --upgrade pip
.\.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env      # then edit .env
```

**macOS / Linux**

```bash
cd ~/mcp-sql-server
python3 -m venv .venv
./.venv/bin/python -m pip install --upgrade pip
./.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env        # then edit .env
```

### Configuration

Settings come from environment variables, or from a `.env` file next to `server.py`.
Variables set in the Claude Desktop config override `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | (required) | Connection URL, see below |
| `MAX_ROWS` | `500` | Maximum rows returned per query (`truncated: true` when more exist) |
| `QUERY_TIMEOUT_SECONDS` | `30` | Per-query time limit |
| `ALLOWED_TABLES` | (all) | Comma-separated tables Claude may see and query, e.g. `orders,customers,dbo.products` |
| `SERVER_NAME` | `sql-database` | Name reported to the client |
| `MCP_AUTH_TOKEN` | (none) | Bearer token for `--http`. **Required** in HTTP mode, at least 32 characters (`python generate_token.py`). Not used over stdio |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | Only for `--http`. Hosting platforms usually set `PORT`. Use `HOST=127.0.0.1` behind a reverse proxy on the same machine |
| `BUSINESS_NOTES_PATH` | `business_notes.md` | Notes file returned by `get_business_notes` |
| `QUERY_LOG_PATH` | `queries.log` | Query log file |
| `ORACLE_SCHEMA` | (none) | Oracle only: the schema that owns the tables, when the read-only user doesn't own them (e.g. `APP_OWNER`). Unqualified table names then resolve there |
| `ORACLE_THICK_MODE` | off | Oracle only: `1` to use Oracle Instant Client (needed for Oracle 11g). See section 2 |
| `ORACLE_CLIENT_LIB_DIR` | (none) | Oracle thick mode only: folder of Oracle Instant Client (Windows/macOS) |

Example `DATABASE_URL` values:

```
mysql+pymysql://user:pass@host:3306/dbname
mariadb+pymysql://user:pass@host:3306/dbname
mssql+pyodbc://user:pass@host:1433/dbname?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes
oracle+oracledb://user:pass@host:1521/?service_name=ORCLPDB1
oracle+oracledb://user:pass@host:1521/ORCL          # SID instead of a service name
sqlite:///sample_sales.db
```

If the password contains `@ : / ? # %` or spaces, URL-encode it:
`python -c "from urllib.parse import quote; print(quote('p@ss:word', safe=''))"` prints `p%40ss%3Aword`.

### Several databases on one server (multi-database mode)

One server, and one connector in Claude, can serve any number of databases. Instead of
`DATABASE_URL`, give each database a short name and a `DB_<NAME>_URL` line:

```
DB_ERP_URL=oracle+oracledb://CLAUDE_RO:...@erp-server:1521/?service_name=ERPPDB
DB_ERP_DESCRIPTION=Oracle ERP: finance, purchasing, inventory
DB_ERP_ORACLE_SCHEMA=ERP_OWNER
DB_SALES_URL=mysql+pymysql://claude_ro:...@yourdomain.com:3306/shop
DB_SALES_DESCRIPTION=Website shop: customers, orders, products
DB_WEB_URL=mariadb+pymysql://claude_ro:...@yourdomain.com:3306/web
```

- The server then has a sixth tool, `list_databases`, and every other tool takes a
  `database` argument (`erp`, `sales`, `web`: the names, lower-cased).
- `DB_<NAME>_DESCRIPTION` tells Claude what each database holds, so it picks the right one.
- Per database you can also set `DB_<NAME>_ALLOWED_TABLES`, `DB_<NAME>_ORACLE_SCHEMA` and
  `DB_<NAME>_BUSINESS_NOTES_PATH`. Business notes default to `business_notes_<name>.md`
  (e.g. `business_notes_erp.md`) when that file exists, else to `BUSINESS_NOTES_PATH`.
- `MAX_ROWS`, `QUERY_TIMEOUT_SECONDS`, `MCP_AUTH_TOKEN`, `SERVER_NAME` and the query log
  are shared. Each `queries.log` line names its database.
- Every database keeps its own read-only checks, timeout, SQL dialect and tips.
- A single query can't join tables from two databases. Claude queries each one and
  combines the results.
- `DATABASE_URL` and `DB_<NAME>_URL` can't be used together. To add a database, add its
  lines and restart the server.
- Anyone with the token can query every database on the server. Use a separate server
  (and token) for databases that only some people may see.

`python smoke_test.py` checks the connection to every database.

### Try it locally (no database server needed)

```powershell
.\.venv\Scripts\python create_sample_db.py          # builds sample_sales.db
.\.venv\Scripts\python -m pytest                     # runs the test suite
$env:DATABASE_URL = "sqlite:///sample_sales.db"
.\.venv\Scripts\python smoke_test.py "SELECT COUNT(*) FROM orders"
```

`smoke_test.py` starts `server.py` exactly as Claude Desktop does (over stdio), lists the tools
and calls `get_database_info`. Run it after you fill in `.env` to check your real connection.

### Integration tests against real servers

`tests/test_integration.py` runs the same checks against real MySQL, MariaDB and SQL Server
databases. It also covers what SQLite can't show: dialect SQL (`TOP` vs `LIMIT`,
`FORMAT` vs `DATE_FORMAT`), the per-dialect timeout settings, the database refusing writes
for the read-only user, MariaDB detection behind a `mysql://` URL, and real column types
(DECIMAL, DATETIME, TIME, UNIQUEIDENTIFIER, VARBINARY, Unicode).

1. Prepare each server with an admin URL. This (re)creates a database called `mcp_test`
   (nothing else is touched), loads the sample data, creates a read-only user
   `mcp_test_ro` with a random password, and writes the URLs to `tests/integration.env`
   (git-ignored):

   ```powershell
   .\.venv\Scripts\python tests\setup_integration_dbs.py mysql   "mysql+pymysql://root:PW@127.0.0.1:3306/"
   .\.venv\Scripts\python tests\setup_integration_dbs.py mariadb "mariadb+pymysql://root:PW@127.0.0.1:3306/"
   .\.venv\Scripts\python tests\setup_integration_dbs.py mssql   "mssql+pyodbc://@localhost\SQLEXPRESS/master?driver=ODBC+Driver+18+for+SQL+Server&trusted_connection=yes&TrustServerCertificate=yes"
   ```

2. Run `.\.venv\Scripts\python -m pytest -rs`. Backends that aren't configured or reachable
   are skipped, with the reason shown.

On the development machine, MySQL 8.4 (port 3307) and a second MariaDB 11.4 (port 3308) run
from `%USERPROFILE%\mcp-test-servers` as plain processes. Start or stop them with
`powershell -ExecutionPolicy Bypass -File tests\test_servers.ps1 start|stop|status`.

You can also explore the server interactively with the MCP Inspector (needs Node.js):

```powershell
npx @modelcontextprotocol/inspector .\.venv\Scripts\python.exe server.py
```

---

## 2. Installing ODBC Driver 18 for SQL Server

SQL Server connections need Microsoft's ODBC driver. MySQL and MariaDB connections don't.

### Windows

1. Download **ODBC Driver 18 for SQL Server** (x64 installer, `msodbcsql.msi`) from Microsoft:
   <https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server>
2. Run the installer and accept the defaults.
3. Check that it's installed (PowerShell):

   ```powershell
   Get-OdbcDriver -Name "ODBC Driver 18*"
   .\.venv\Scripts\python -c "import pyodbc; print(pyodbc.drivers())"
   ```

   The list must contain `ODBC Driver 18 for SQL Server`.

### macOS (Homebrew)

```bash
brew tap microsoft/mssql-release https://github.com/Microsoft/homebrew-mssql-release
brew update
HOMEBREW_ACCEPT_EULA=Y brew install msodbcsql18 mssql-tools18
./.venv/bin/python -c "import pyodbc; print(pyodbc.drivers())"
```

This also installs `unixODBC`, which pyodbc needs.

> ODBC Driver 18 encrypts connections by default. If your SQL Server uses a self-signed
> certificate (common on-premises), add `&TrustServerCertificate=yes` to `DATABASE_URL`.
> If it has a proper certificate, leave that out.

### Oracle (python-oracledb)

Oracle needs no extra install for **Oracle Database 12.1 and later**: `python-oracledb`
(in `requirements.txt`) connects in its "thin" mode, in pure Python.

**Oracle 11g** (and some features like native network encryption) need "thick" mode, which
uses Oracle Instant Client:

1. Download **Oracle Instant Client Basic** (64-bit, any recent version) from
   <https://www.oracle.com/database/technologies/instant-client/downloads.html> and unzip it,
   e.g. to `C:\oracle\instantclient_23_6`. On Windows it also needs the Visual C++
   Redistributable listed on the download page.
2. Set `ORACLE_THICK_MODE=1` and `ORACLE_CLIENT_LIB_DIR=C:\oracle\instantclient_23_6`.
   On Linux, leave `ORACLE_CLIENT_LIB_DIR` unset and put the folder in `LD_LIBRARY_PATH`
   (or run `ldconfig`) instead.

`DPY-3010` ("connections to this database server version are not supported") means you need
thick mode. `DPI-1047` means thick mode can't find Instant Client.

---

## 3. Creating a read-only database user

Do this first. The server blocks writes in several ways (see Security notes), but the
strongest protection is a database account that can't write at all.

### MySQL / MariaDB

```sql
-- Replace the host part ('%') with the IP or subnet the server connects from, if you can.
CREATE USER 'claude_ro'@'%' IDENTIFIED BY 'use-a-long-random-password';
GRANT SELECT ON sales.* TO 'claude_ro'@'%';

-- Or grant only specific tables:
-- GRANT SELECT ON sales.orders    TO 'claude_ro'@'%';
-- GRANT SELECT ON sales.customers TO 'claude_ro'@'%';

-- Lets describe_table read view definitions (optional):
-- GRANT SHOW VIEW ON sales.* TO 'claude_ro'@'%';
```

Then use `mysql+pymysql://claude_ro:...@host:3306/sales`, or `mariadb+pymysql://...` for MariaDB.

### SQL Server

```sql
USE master;
CREATE LOGIN claude_ro WITH PASSWORD = 'Use-A-Long-Random-Passw0rd!';

USE erp;   -- your database
CREATE USER claude_ro FOR LOGIN claude_ro;
ALTER ROLE db_datareader ADD MEMBER claude_ro;

-- Optional: hide a sensitive schema completely
-- DENY SELECT ON SCHEMA::hr TO claude_ro;
```

The login needs SQL Server authentication enabled ("SQL Server and Windows Authentication
mode"). If `list_tables` shows no row counts, also run `GRANT VIEW DEFINITION TO claude_ro;`.

### Oracle

In Oracle every user is its own schema, so the read-only user normally reads another
schema's tables (here `APP_OWNER`). Run as a DBA:

```sql
CREATE USER claude_ro IDENTIFIED BY "Use-A-Long-Random-Passw0rd";
GRANT CREATE SESSION TO claude_ro;

-- One grant per table or view Claude may read:
GRANT SELECT ON app_owner.orders    TO claude_ro;
GRANT SELECT ON app_owner.customers TO claude_ro;

-- Or, generate the grants for every table of the schema:
-- SELECT 'GRANT SELECT ON app_owner.' || table_name || ' TO claude_ro;'
--   FROM all_tables WHERE owner = 'APP_OWNER';
```

Don't grant `SELECT ANY TABLE`, `EXECUTE` on packages, or any role beyond `CREATE SESSION`.
Then set `ORACLE_SCHEMA=APP_OWNER`, so `list_tables`, `describe_table` and unqualified table
names in queries use that schema. Claude can still reach other schemas it has grants on
with `schema.table`.

---

## 4. Claude Desktop setup

### Where the config file is

| OS | Path |
|---|---|
| Windows | `%APPDATA%\Claude\claude_desktop_config.json` (e.g. `C:\Users\<you>\AppData\Roaming\Claude\claude_desktop_config.json`) |
| macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |

The easiest way to open it: Claude Desktop → **Settings → Developer → Edit Config**. If the
file doesn't exist yet, create it.

### Example: three databases, one server.py

Each entry runs its own copy of `server.py` with its own `DATABASE_URL`. Always use the
**venv's python** (not plain `python`), so the right packages are found.

**Windows** (backslashes doubled in JSON):

```json
{
  "mcpServers": {
    "sales-mysql": {
      "command": "C:\\Zohaib Ahmed\\MCP Server\\.venv\\Scripts\\python.exe",
      "args": ["C:\\Zohaib Ahmed\\MCP Server\\server.py"],
      "env": {
        "DATABASE_URL": "mysql+pymysql://claude_ro:REPLACE_ME@10.0.0.5:3306/sales",
        "SERVER_NAME": "sales-mysql",
        "MAX_ROWS": "500",
        "QUERY_TIMEOUT_SECONDS": "30"
      }
    },
    "erp-mssql": {
      "command": "C:\\Zohaib Ahmed\\MCP Server\\.venv\\Scripts\\python.exe",
      "args": ["C:\\Zohaib Ahmed\\MCP Server\\server.py"],
      "env": {
        "DATABASE_URL": "mssql+pyodbc://claude_ro:REPLACE_ME@erp-sql.local:1433/erp?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes",
        "SERVER_NAME": "erp-mssql",
        "ALLOWED_TABLES": "dbo.Customers,dbo.SalesOrders,dbo.SalesOrderLines,dbo.Products"
      }
    },
    "web-mariadb": {
      "command": "C:\\Zohaib Ahmed\\MCP Server\\.venv\\Scripts\\python.exe",
      "args": ["C:\\Zohaib Ahmed\\MCP Server\\server.py"],
      "env": {
        "DATABASE_URL": "mariadb+pymysql://claude_ro:REPLACE_ME@web-db.local:3306/shop",
        "SERVER_NAME": "web-mariadb",
        "BUSINESS_NOTES_PATH": "C:\\Zohaib Ahmed\\MCP Server\\notes\\web_business_notes.md"
      }
    }
  }
}
```

**macOS:**

```json
{
  "mcpServers": {
    "sales-mysql": {
      "command": "/Users/you/mcp-sql-server/.venv/bin/python",
      "args": ["/Users/you/mcp-sql-server/server.py"],
      "env": {
        "DATABASE_URL": "mysql+pymysql://claude_ro:REPLACE_ME@10.0.0.5:3306/sales",
        "SERVER_NAME": "sales-mysql"
      }
    },
    "erp-mssql": {
      "command": "/Users/you/mcp-sql-server/.venv/bin/python",
      "args": ["/Users/you/mcp-sql-server/server.py"],
      "env": {
        "DATABASE_URL": "mssql+pyodbc://claude_ro:REPLACE_ME@erp-sql.local:1433/erp?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes",
        "SERVER_NAME": "erp-mssql"
      }
    },
    "web-mariadb": {
      "command": "/Users/you/mcp-sql-server/.venv/bin/python",
      "args": ["/Users/you/mcp-sql-server/server.py"],
      "env": {
        "DATABASE_URL": "mariadb+pymysql://claude_ro:REPLACE_ME@web-db.local:3306/shop",
        "SERVER_NAME": "web-mariadb"
      }
    }
  }
}
```

To try it with the sample data first, use one entry with
`"DATABASE_URL": "sqlite:///sample_sales.db"` (relative SQLite paths resolve next to
`server.py`).

After editing, **fully quit** Claude Desktop (Windows: right-click the tray icon → Quit;
macOS: Cmd+Q) and start it again. The servers appear under the tools/connectors menu in the
chat box.

If you keep the password in `.env` instead of the config, omit `DATABASE_URL` from `env`.
Note that a single `.env` only covers one database, so for several databases put each
`DATABASE_URL` in its config entry.

### Business notes per database

`get_business_notes` returns `business_notes.md` by default. Point each instance at its own
file with `BUSINESS_NOTES_PATH` (as `web-mariadb` does above). Write your definitions there,
e.g. "revenue = orders.total_amount, exclude cancelled orders".

---

## 5. Example questions to ask Claude

- "Who are my top 10 customers by revenue in October 2026?"
- "Show my top 10 orders in October 2026."
- "How did revenue in October 2026 compare with September and November?"
- "Which products sold the most units last month?"
- "How many orders were cancelled in October 2026, and what were they worth?"
- "What's our average order value by country?"
- "Using erp-mssql, list customers with no orders in the last 90 days."

Claude will call `get_database_info` and `get_business_notes`, look at the tables, then run
SQL in the right dialect. Ask it to show the SQL if you want to check its working.

---

## 6. Troubleshooting

**Where are the logs?**

| What | Where |
|---|---|
| Claude Desktop's MCP logs (startup errors, tracebacks) | Windows: `%APPDATA%\Claude\logs\` (`mcp.log`, `mcp-server-<name>.log`). macOS: `~/Library/Logs/Claude/` |
| Every query Claude ran (time, SQL, rows, duration, error) | `queries.log` next to `server.py` (one JSON object per line) |
| Server diagnostics | stderr, which ends up in the Claude Desktop log above |

**Connection errors** (`Could not connect to the database: ...`)
- Check host, port, database name, user and password in `DATABASE_URL`. URL-encode special
  characters in the password.
- Make sure the database accepts remote connections and the firewall allows the port
  (3306 for MySQL/MariaDB, 1433 for SQL Server, 1521 for Oracle).
- Run `python smoke_test.py` from the project folder: it shows the database's own error.
- `Access denied` / `Login failed`: wrong credentials, or the MySQL user's host part doesn't
  match where you connect from.
- SQL Server SSL/certificate errors: add `&TrustServerCertificate=yes`.
- Oracle `ORA-12514` / `DPY-6001`: the service name is wrong. Ask the DBA for it, or run
  `SELECT SYS_CONTEXT('USERENV', 'SERVICE_NAME') FROM DUAL` in a working session.
- Oracle `ORA-01017`: wrong user name or password (Oracle passwords are case-sensitive).
- Oracle `DPY-3010` / `DPI-1047`: see section 2, "Oracle".
- Oracle `list_tables` is empty: the tables belong to another schema. Set `ORACLE_SCHEMA`.

**ODBC driver not found** (`Can't open lib 'ODBC Driver 18 for SQL Server'` or
`Data source name not found`)
- Install the driver (section 2) and check `python -c "import pyodbc; print(pyodbc.drivers())"`.
- The name in the URL must match exactly: `driver=ODBC+Driver+18+for+SQL+Server`.
- Windows: install the 64-bit driver for 64-bit Python.

**Server not showing in Claude Desktop**
- Fully quit and restart Claude Desktop after editing the config.
- Validate the JSON (a missing comma or single backslash breaks the whole file). On Windows
  every `\` must be `\\`.
- `command` must be the full path to the venv's `python.exe` / `python`.
- Open the Claude Desktop logs (above) and look for `mcp-server-<name>.log`.
- Run the exact command from the config in a terminal, e.g.
  `"C:\Zohaib Ahmed\MCP Server\.venv\Scripts\python.exe" "C:\Zohaib Ahmed\MCP Server\server.py"`:
  a configuration error is printed immediately. (A working server waits silently for input:
  press Ctrl+C.)
- Claude Desktop from the Microsoft Store may keep its config under
  `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\`. Use
  Settings → Developer → Edit Config to open the right file.

**Queries are rejected**
- Only one `SELECT` (or `WITH ... SELECT`) per call. Keywords such as `UPDATE`, `SET` or
  `INTO` are blocked even in places like `SELECT ... FOR UPDATE` or `CHARACTER SET`. The
  error message says which word triggered it, and Claude normally rewrites the query.
- With `ALLOWED_TABLES` set, any reference to another table (including system catalogs) is
  rejected.

**Queries time out**: raise `QUERY_TIMEOUT_SECONDS`, or ask Claude to aggregate or filter more.

**Wrong-dialect SQL**: SQL Server answers `SELECT ... LIMIT 5` with only
`Incorrect syntax near '5'`. When a failed query contains a word from another dialect
(`LIMIT`, `NOW()` or `DATE_FORMAT` on SQL Server; `TOP`, `GETDATE()` or `DATEADD` on
MySQL/MariaDB; `LIMIT`, `TOP`, `NOW()` or `IFNULL` on Oracle), the error gets a hint with the right syntax, so Claude can fix it on the
next try.

---

## 7. Security notes

1. **Use a read-only database user first** (section 3). Everything else is defence in depth.
2. **Keep `.env` private.** It holds the database password. It's in `.gitignore`; never commit
   it or share it. `claude_desktop_config.json` contains passwords too if you put them there.
   The server never logs the password (URLs are logged with `***`).
3. **HTTP mode requires a bearer token, and HTTPS.** `python server.py --http` refuses to
   start unless `MCP_AUTH_TOKEN` is set to at least 32 characters. Every request except
   `GET /health` must send `Authorization: Bearer <token>`. Tokens are compared in constant
   time. Failed attempts get `401` and are logged to stderr with the client IP and time,
   never the token. The token travels in every request, so expose the server only over
   **HTTPS** (section 8). Treat the token like the database password: anyone who has it can
   query the database. To rotate it, generate a new one, update `MCP_AUTH_TOKEN`, restart
   the server and re-add the connector in Claude.
4. `ALLOWED_TABLES` narrows what Claude sees, but it works by inspecting the SQL. For hard
   isolation, grant the database user `SELECT` only on those tables.
5. Data returned by queries is sent to Claude. Don't point the server at data you aren't
   allowed to share, and use `ALLOWED_TABLES` or database permissions to leave out sensitive
   tables.

### How "read-only" is enforced

1. **SQL checks** (before anything reaches the database):
   - comments are stripped by a dialect-aware lexer (MySQL `#` and `-- ` rules, SQL Server
     `[brackets]`, Oracle `q'[...]'` strings); MySQL executable comments `/*! ... */` are
     rejected;
   - the statement must start with `SELECT` or `WITH`;
   - only one statement: any `;` other than a single trailing one is rejected;
   - these keywords are blocked as whole words, case-insensitively, outside string
     literals: `INSERT UPDATE DELETE MERGE DROP ALTER CREATE TRUNCATE GRANT REVOKE EXEC
     EXECUTE CALL INTO REPLACE LOAD HANDLER LOCK SET`, plus `DENY RENAME UPSERT COMMIT
     ROLLBACK SAVEPOINT BEGIN OUTFILE DUMPFILE LOAD_FILE SHUTDOWN KILL RECONFIGURE DBCC
     BACKUP RESTORE BULK OPENROWSET OPENQUERY OPENDATASOURCE WAITFOR USE ATTACH DETACH PRAGMA
     VACUUM`, and the SQL Server lock hints `UPDLOCK XLOCK TABLOCK TABLOCKX HOLDLOCK`, which
     hold locks that writers would wait on (`WITH (NOLOCK)` is allowed). Column names such
     as `updated_at` or `created_by` are not affected. The one
     exception is the string function `REPLACE(...)`: a `REPLACE` statement can never start
     a query here, so the function stays usable;
   - for MySQL/MariaDB the query is checked under both backslash-escape modes, so quoting
     tricks can't hide code;
   - Oracle only: database links (`table@link`), `DECLARE`, and built-in packages that can
     write, run dynamic SQL, sleep or reach the network (`DBMS_*`, `UTL_*`, `OWA_*`,
     `APEX_*`, `CTX_*`, `HTTPURITYPE` and similar) are rejected. `DBMS_LOB` and
     `DBMS_RANDOM` stay allowed;
   - `ALLOWED_TABLES` is enforced on every `FROM`/`JOIN` and on any identifier naming a
     hidden table.
2. **Session settings**: MySQL/MariaDB sessions run `SET SESSION TRANSACTION READ ONLY`;
   Oracle runs `SET TRANSACTION READ ONLY` at the start of every transaction; SQLite runs
   `PRAGMA query_only = ON`. On Oracle, a function owned by another user that uses an
   autonomous transaction could still write, which is one more reason to grant the
   read-only user nothing but `SELECT`.
3. **Timeouts** are set in code before each query: MySQL `SET SESSION max_execution_time`,
   MariaDB `SET SESSION max_statement_time`, SQL Server the pyodbc query timeout, Oracle
   the python-oracledb `call_timeout`.
4. **Rollback**: every connection is rolled back after use.
5. **Row cap**: rows are fetched with `fetchmany(MAX_ROWS + 1)`. The SQL is never rewritten.
   On MySQL/MariaDB results are streamed, so large results aren't loaded into memory.

---

## 8. Deploying for Claude web

Claude web (claude.ai), the Claude mobile apps and Cowork can't start `server.py` on your
computer the way Claude Desktop does. They connect **from Anthropic's cloud** to a remote MCP
server. So you run the server in HTTP mode on a machine that:

- can reach your database, and
- is reachable from the internet over **HTTPS on port 443**. Claude can't connect to plain
  `http://` or to a URL with another port.

**The MCP endpoint URL to give Claude is `https://<your-domain>/mcp`**: exactly the path
`/mcp`, no trailing slash. `GET /health` returns only `{"status":"ok"}` and is meant for
uptime checks. It needs no token and never touches the database.

### Step 1: Create a read-only database user and a token

Create the read-only user from section 3. Then generate the bearer token:

```bash
python generate_token.py          # 64 random URL-safe characters
```

Keep the token somewhere safe, such as a password manager. You'll enter it twice: in the
server's environment and in Claude.

### Step 2: Run the server behind HTTPS

The server speaks plain HTTP. HTTPS comes from a reverse proxy in front of it. The simplest is
[Caddy](https://caddyserver.com/docs/install), which gets and renews a Let's Encrypt
certificate by itself.

**Option A: a Linux VM (Ubuntu/Debian) with systemd and Caddy**

```bash
# 1. Code and Python environment
sudo useradd --system --home /opt/sql-mcp sqlmcp
sudo mkdir -p /opt/sql-mcp && sudo chown $USER /opt/sql-mcp
cp server.py business_notes.md requirements.txt generate_token.py /opt/sql-mcp/
cd /opt/sql-mcp
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
sudo chown -R sqlmcp /opt/sql-mcp

# 2. SQL Server only: ODBC Driver 18 (Ubuntu; Microsoft's documented steps)
curl -sSL -O https://packages.microsoft.com/config/ubuntu/$(grep VERSION_ID /etc/os-release | cut -d '"' -f 2)/packages-microsoft-prod.deb
sudo dpkg -i packages-microsoft-prod.deb && rm packages-microsoft-prod.deb
sudo apt-get update && sudo ACCEPT_EULA=Y apt-get install -y msodbcsql18
```

Put the settings in `/etc/sql-mcp.env`, readable by root only (`sudo chmod 600 /etc/sql-mcp.env`):

```
DATABASE_URL=mysql+pymysql://claude_ro:REPLACE_ME@db.internal:3306/sales
MCP_AUTH_TOKEN=REPLACE_WITH_OUTPUT_OF_generate_token.py
SERVER_NAME=sales-mysql
HOST=127.0.0.1
PORT=8000
```

`HOST=127.0.0.1` keeps the plain-HTTP port private: only Caddy can reach it.

Create `/etc/systemd/system/sql-mcp.service`:

```ini
[Unit]
Description=Read-only SQL MCP server
After=network-online.target
Wants=network-online.target

[Service]
User=sqlmcp
WorkingDirectory=/opt/sql-mcp
EnvironmentFile=/etc/sql-mcp.env
ExecStart=/opt/sql-mcp/.venv/bin/python server.py --http
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=full
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Start it with `sudo systemctl daemon-reload && sudo systemctl enable --now sql-mcp`. Logs,
including rejected requests, are in `journalctl -u sql-mcp -f`.

Point a DNS name (e.g. `mcp.example.com`) at the VM, open ports 80 and 443, install Caddy,
and set `/etc/caddy/Caddyfile` to:

```
mcp.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Then run `sudo systemctl reload caddy`. Caddy passes the client address in
`X-Forwarded-For`. The server trusts that header only from 127.0.0.1, so its logs show the
real client IP.

**Option B: a Windows server.** Put `DATABASE_URL`, `MCP_AUTH_TOKEN`, `HOST=127.0.0.1` and
`PORT=8000` in the `.env` file next to `server.py`. Run
`C:\path\to\.venv\Scripts\python.exe C:\path\to\server.py --http` at startup, for example as a
Task Scheduler task "At system startup" whether or not a user is logged on. Put
[Caddy for Windows](https://caddyserver.com/docs/install) in front of it with the same
Caddyfile.

**Option C: a Python web-service host.** Any platform that runs a Python web service from a
start command and gives it an HTTPS URL works:

- install command: `pip install -r requirements.txt`
- start command: `python server.py --http`
- environment variables: `DATABASE_URL`, `MCP_AUTH_TOKEN` (and optionally `SERVER_NAME`,
  `ALLOWED_TABLES`, ...). Leave `HOST` unset so it defaults to `0.0.0.0`; the platform sets
  `PORT`.
- health check path: `/health`

**Option D: cPanel shared hosting (e.g. Namecheap) with "Setup Python App".** See
[Hosting on cPanel](#hosting-on-cpanel-namecheap-and-similar) below.

SQL Server needs ODBC Driver 18 on the host, which most Python hosting images don't include.
For SQL Server, prefer option A or B. MySQL, MariaDB and Oracle 12.1+ need nothing extra.

On every option, the database's firewall must allow connections from the MCP server.

### Hosting on cPanel (Namecheap and similar)

cPanel runs Python apps with Phusion Passenger, which speaks WSGI. `passenger_wsgi.py`
serves the same app as `server.py --http` (same `/mcp` endpoint, bearer token and
`/health`), in a mode suited to Passenger: no session state is kept between requests and
each reply is plain JSON. You don't run `server.py` yourself, and `HOST`/`PORT` are unused.

**Before you start, check three things:**

1. **Your plan has "Setup Python App"** in cPanel (Software section), offering **Python 3.10
   or newer**. Older Python versions won't work.
2. **The host can reach your database.** For MySQL on the same cPanel account, use
   `localhost`. For any other database, the host's outgoing firewall must allow the port.
   Shared hosts often block outgoing connections to non-web ports such as 1521 (Oracle) or
   1433 (SQL Server); ask the host's support to open it to your database's IP. The
   database's own firewall must also accept the hosting server's IP (cPanel shows it under
   "Shared IP Address").
3. **Should this database be reachable from a shared host at all?** For a company database
   such as a production ERP, step 2 means opening the database port to the internet,
   limited to a server shared with other customers. Prefer running the server inside your
   network and publishing only the MCP endpoint, with a Cloudflare Tunnel (section 9) or
   option B, so the database port never leaves your network.

**Steps**

1. **Subdomain and HTTPS.** In cPanel → Domains, create a subdomain such as
   `mcp.example.com`. Then in cPanel → SSL/TLS Status, run AutoSSL so it gets a certificate.
   Use the subdomain's root as the app URL: a sub-path such as `example.com/mcp-app` doesn't
   work with the `/health` check.
2. **Upload the files** to a folder **outside `public_html`**, e.g. `/home/USER/sql-mcp`,
   with File Manager or SFTP: `server.py`, `passenger_wsgi.py`, `requirements.txt`,
   `business_notes.md`. Outside `public_html`, nothing in the folder (including a `.env`)
   can be downloaded from the web.
3. **Create the app** in cPanel → Setup Python App → Create Application:

   | Field | Value |
   |---|---|
   | Python version | 3.12 (or the newest offered, at least 3.10) |
   | Application root | `sql-mcp` |
   | Application URL | `mcp.example.com` (leave the path empty) |
   | Application startup file | `passenger_wsgi.py` |
   | Application Entry point | `application` |
   | Passenger log file | `/home/USER/sql-mcp/passenger.log` |

   Under **Environment variables**, add `DATABASE_URL`, `MCP_AUTH_TOKEN` (from
   `python generate_token.py` on your computer), `SERVER_NAME`, and optionally
   `ALLOWED_TABLES`, `MAX_ROWS`, `QUERY_TIMEOUT_SECONDS`, `ORACLE_SCHEMA`. (Alternatively,
   put them in a `.env` file in the app folder, permissions `600`.) Click **Create**.
4. **Install the packages.** In the app's page, under "Configuration files", enter
   `requirements.txt` and click **Run Pip Install**. Or, from cPanel → Terminal, run the
   command the app page shows at the top ("Enter to the virtual environment"), then:

   ```bash
   cd ~/sql-mcp && pip install -r requirements.txt
   ```

   If `pyodbc` fails to install, remove that line from `requirements.txt`: only SQL Server
   needs it.
5. **Restart** the app (button on its page) and check it from your own computer:

   ```bash
   curl https://mcp.example.com/health          # {"status": "ok"}
   python check_endpoint.py https://mcp.example.com
   ```

6. **Add the connector in Claude** with the URL `https://mcp.example.com/mcp` and your token
   (Step 4 below).

After changing an environment variable, `.env` or a file, click **Restart** on the app's page
(or run `touch ~/sql-mcp/tmp/restart.txt`). Passenger starts the app on the first request
and stops it when idle, so the first request after a quiet period takes a few seconds longer.

**Logs:** server messages, configuration errors and rejected requests go to the Passenger
log file set in step 3. Every query is in `~/sql-mcp/queries.log`.

**cPanel troubleshooting**

| Symptom | Cause and fix |
|---|---|
| `503` with `"server_misconfigured"` | A setting is missing or wrong (e.g. no `MCP_AUTH_TOKEN`, bad `DATABASE_URL`). The reason is in the Passenger log. |
| `403 Forbidden` (HTML page) on `/mcp`, mostly on `run_query` | The host's web application firewall (ModSecurity / Imunify360) blocks requests that contain SQL. Ask support to disable ModSecurity for the subdomain, or switch it off in cPanel → ModSecurity if your plan has it. |
| Every request `401`, log says `missing Authorization header` | The web server isn't passing the header on. Ask support to pass the `Authorization` header to Passenger apps. |
| `Could not connect to the database` with a timeout | Outgoing port blocked, or the database firewall doesn't allow the hosting IP (see "Before you start"). |
| "Incomplete response received from application", or the app won't start | Look in the Passenger log. Usually a package is missing (run pip install again) or the Python version is older than 3.10. |

### Step 3: Check it from outside

```bash
TOKEN=...   # your token
curl https://mcp.example.com/health                       # {"status": "ok"}
curl -i -X POST https://mcp.example.com/mcp               # HTTP/1.1 401 Unauthorized
curl -X POST https://mcp.example.com/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"1"}}}'
# -> a response containing "serverInfo"
```

Or run all four checks at once (it reads the token from `MCP_AUTH_TOKEN` or `.env`):

```bash
python check_endpoint.py https://mcp.example.com
```

### Step 4: Add the connector in Claude

1. Open the connector settings:
   - **Free, Pro, Max, Ultra:** [claude.ai/customize/connectors](https://claude.ai/customize/connectors),
     then **Add** → **Add custom connector**.
   - **Team, Enterprise:** an Owner opens **Organization settings → Connectors**, then **Add** →
     custom connector (type **Web**).
2. **URL:** `https://mcp.example.com/mcp`. Name it, e.g. `Sales DB`.
3. **Authentication / sign-in:** choose **No sign-in**. This server has no OAuth. If Claude
   pre-selects an OAuth option, change it.
4. **Request headers:** add header **`authorization`** (it's in the list of standard names)
   with the value **`Bearer <your token>`**: the word `Bearer`, a space, then the token. Claude
   sends the value exactly as entered and doesn't add `Bearer` for you. Mark it **Required**.
   (If your dialog has a **Sign-in method** menu instead, choose **API key**, paste only the
   token, and set **Send as** to **Authorization: Bearer**.)
5. Click **Add**. In a chat, open **+** → **Connectors** and turn the connector on.

Notes:

- You can't edit a connector's URL or credentials after adding it. To rotate the token,
  update `MCP_AUTH_TOKEN`, restart the server, then remove the connector and add it again.
- On Team and Enterprise plans, everyone who uses the connector shares the token's access.
  Use `ALLOWED_TABLES` and database permissions to limit what that exposes.
- Optional extra lock: let your firewall accept port 443 only from Anthropic's published
  [IP addresses](https://platform.claude.com/docs/en/api/ip-addresses) (plus your own, for
  testing).
- Other clients use the same URL and header. For example, in Claude Code run
  `claude mcp add --transport http sales-db https://mcp.example.com/mcp --header "Authorization: Bearer <token>"`.
  The Messages API MCP connector takes the token as `authorization_token`.

### Troubleshooting the remote connector

| Symptom | Check |
|---|---|
| Claude says it can't connect | `curl https://<domain>/health` from another network. The URL must be `https://`, port 443, ending in `/mcp`. |
| `401` in the server log (`reason=missing Authorization header`) | The connector has no `authorization` request header. Remove the connector and add it again with the header. |
| `401` with `reason=invalid token` | The value must be `Bearer <token>` with the exact token. Check for missing `Bearer `, extra spaces or an old token. |
| `401` with `reason=Authorization scheme is not Bearer` | The value lacks the `Bearer ` prefix (or **Send as** was set to "no prefix"). |
| Server exits right away with `MCP_AUTH_TOKEN is not set` / `too short` | Set a token of 32+ characters (`python generate_token.py`). |
| Tools appear but every query fails with a connection error | The MCP host can't reach the database: check `DATABASE_URL` and the database firewall. |

---

## 9. Testing from claude.ai with Cloudflare Tunnel

To try the server from claude.ai without a domain, a hosting account or a Cloudflare
account, `tunnel.ps1` (Windows) runs it on your PC and gives it a temporary public HTTPS
URL through a Cloudflare *quick tunnel* (`https://<random-words>.trycloudflare.com`).
**This is for testing only.** For permanent use, see section 8.

### One-time setup

1. Do sections 1 and 3: the virtual environment and a read-only database user.
2. Put your settings in `.env`:

   ```ini
   DATABASE_URL=mysql+pymysql://cpaneluser_ro:password@your-cpanel-host:3306/cpaneluser_sales
   MCP_AUTH_TOKEN=
   ```

   Leave `MCP_AUTH_TOKEN` empty: `tunnel.ps1` generates one and saves it here.

3. Install `cloudflared` (no admin rights needed). Download `cloudflared-windows-amd64.exe` from
   [github.com/cloudflare/cloudflared/releases/latest](https://github.com/cloudflare/cloudflared/releases/latest)
   and save it as `tools\cloudflared.exe` in this folder. If `cloudflared` is already
   on your PATH, the script uses that instead.
4. With cPanel MySQL: in **cPanel → Remote MySQL**, add your PC's public IP address.

### Commands

Run these from the project folder, in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\tunnel.ps1 start    # start and check, then print connector settings
powershell -ExecutionPolicy Bypass -File .\tunnel.ps1 status   # running?, current URL, last 10 log lines
powershell -ExecutionPolicy Bypass -File .\tunnel.ps1 stop     # stop the server and the tunnel
```

`start` does the following, and stops at the first problem:

1. Reads `.env` (environment variables take precedence). If `MCP_AUTH_TOKEN` is missing or
   shorter than 32 characters, it generates a new one and saves it to `.env`.
2. Runs `smoke_test.py`. If the database connection fails, it shows the error and starts nothing.
3. Starts `server.py --http` on **127.0.0.1:8000** only, so other devices on your network
   can't reach it; only the tunnel can. It then waits for `/health`.
4. Starts `cloudflared tunnel --url http://localhost:8000` and reads the public URL from the log.
5. Runs `check_endpoint.py` through the public URL. Each check must pass:
   - `/health` returns `{"status":"ok"}`.
   - `/mcp` without a token returns 401.
   - `/mcp` with a wrong token returns 401.
   - The MCP client lists the 5 tools.

   If any check fails, it stops both processes.
6. Saves the process IDs and URL to `logs\tunnel_state.json`, then prints what to enter in claude.ai:

   | Field | Value |
   |---|---|
   | Remote MCP server URL | `https://<random-words>.trycloudflare.com/mcp` |
   | Authentication | No sign-in |
   | Request header name | `Authorization` (listed as `authorization`) |
   | Request header value | `Bearer <your token>` |

   Add it in **claude.ai → Customize → Connectors → Add custom connector** (more detail in
   section 8, step 4). Then, in a chat, turn the connector on under **+ → Connectors**.

Logs: `logs\server.log` (the server, including rejected requests) and `logs\tunnel.log`
(cloudflared). The token is printed only on screen at the end of `start`. It is never
written to the logs or to the state file, and the database password is always masked.
`logs\` and `tools\` are in `.gitignore`.

### Notes

- **The URL changes every time the tunnel restarts.** In claude.ai, remove the old
  connector and add it again with the new URL. Connectors can't be edited, but the token
  stays the same.
- **It only works while your PC is on and the tunnel is running.** Sleep, shutdown,
  `tunnel.ps1 stop` or losing the internet connection takes it offline. Run `status` to check.
- **If your internet IP changes, update cPanel → Remote MySQL** with the new address.
  Otherwise `start` fails at the smoke test with "Can't connect to MySQL server".
- Anyone who has both the URL and the token can query the database through it. The
  URL is random but not secret, so the token is what protects it. Use a read-only user,
  and run `stop` when you're done testing.
- Quick tunnels have no uptime guarantee and Cloudflare may rate-limit them. That's fine
  for testing, but not for daily use.

| Problem | Fix |
|---|---|
| `DATABASE_URL still contains template placeholders` | Replace `<...>` parts in `.env` with real values. |
| Smoke test: `Can't connect to MySQL server` / `getaddrinfo failed` | Wrong host in `DATABASE_URL`, or your IP isn't in cPanel → Remote MySQL. |
| `Port 8000 is already in use` | Run `tunnel.ps1 stop`, or close the program using port 8000. |
| `Already running` | It's already started: `status` shows the URL. |
| No `trycloudflare.com` URL within 60 seconds | Check `logs\tunnel.log`. A firewall or antivirus may block cloudflared (it needs outbound UDP 7844 or TCP 443). |
| claude.ai can't connect, but `start` passed | The URL changed (re-add the connector), or the tunnel was stopped. Run `status`. |
