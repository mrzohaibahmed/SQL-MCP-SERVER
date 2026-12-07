# Read-only SQL MCP server

Lets Claude **read** your databases: MySQL, MariaDB, Microsoft SQL Server and Oracle.
Claude can look at tables and run `SELECT` queries. It **cannot change anything**.

## How it stays read-only and secure

1. **Only one `SELECT` per query.** `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`,
   `EXEC`, multiple statements and similar are rejected before they reach the database.
2. **Read-only connection.** Every session or transaction is set to read-only, and
   every query is rolled back afterwards.
3. **Limits.** Each query has a time limit (`QUERY_TIMEOUT_SECONDS`) and a row limit
   (`MAX_ROWS`).
4. **Read-only database user.** You create a user that can only `SELECT` (step 2). This is
   the most important protection.
5. **Token.** In web mode (claude.ai), every request needs your secret token.
6. **Nothing leaks.** Passwords are never logged or shown. Every query is written to
   `queries.log`.

---

## Step 1: Install

You need Python 3.10 or newer.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env
```

(macOS/Linux: `python3 -m venv .venv`, `./.venv/bin/python -m pip install -r requirements.txt`,
`cp .env.example .env`.)

**SQL Server only:** also install Microsoft's
[ODBC Driver 18 for SQL Server](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server).

**Oracle 11g only** (12c and newer need nothing extra): install
[Oracle Instant Client](https://www.oracle.com/database/technologies/instant-client/downloads.html)
and add `ORACLE_THICK_MODE=1` and `ORACLE_CLIENT_LIB_DIR=C:\path\to\instantclient` to `.env`.

---

## Step 2: Create a read-only database user

**MySQL / MariaDB**
```sql
CREATE USER 'claude_ro'@'%' IDENTIFIED BY 'a-long-random-password';
GRANT SELECT ON sales.* TO 'claude_ro'@'%';
```
(On cPanel hosting: MySQL Databases → add a user → add it to the database with only
**SELECT** ticked.)

**SQL Server**
```sql
CREATE LOGIN claude_ro WITH PASSWORD = 'A-long-random-Passw0rd!';
USE erp;
CREATE USER claude_ro FOR LOGIN claude_ro;
ALTER ROLE db_datareader ADD MEMBER claude_ro;
```

**Oracle** (ask your DBA)
```sql
CREATE USER claude_ro IDENTIFIED BY "A-long-random-Passw0rd";
GRANT CREATE SESSION TO claude_ro;
GRANT SELECT ON erp_owner.orders TO claude_ro;      -- one line per table
GRANT SELECT ON erp_owner.customers TO claude_ro;
```
Then set `ORACLE_SCHEMA=ERP_OWNER` (the owner of the tables) in `.env`.

Don't share sensitive tables (payroll, bank details, passwords, personal data).

---

## Step 3: Fill in `.env`

**One database:**
```
DATABASE_URL=mysql+pymysql://claude_ro:PASSWORD@host:3306/sales
```

| Database | `DATABASE_URL` |
|---|---|
| MySQL | `mysql+pymysql://user:pass@host:3306/dbname` |
| MariaDB | `mariadb+pymysql://user:pass@host:3306/dbname` |
| SQL Server | `mssql+pyodbc://user:pass@host:1433/dbname?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes` |
| Oracle | `oracle+oracledb://user:pass@host:1521/?service_name=SERVICE` |

**Several databases in one server:** use `DB_<NAME>_URL` lines instead of `DATABASE_URL`.
Claude sees the names and picks the right database:
```
DB_ERP_URL=oracle+oracledb://claude_ro:PASSWORD@erp-server:1521/?service_name=ERPPDB
DB_ERP_DESCRIPTION=Oracle ERP: finance, purchasing, inventory
DB_ERP_ORACLE_SCHEMA=ERP_OWNER
DB_SALES_URL=mysql+pymysql://claude_ro:PASSWORD@db.example.com:3306/sales
DB_SALES_DESCRIPTION=Website shop: customers, orders, products
```

If a password contains `@ : / ? # %`, encode it:
`python -c "from urllib.parse import quote; print(quote('p@ss:word', safe=''))"`.

**Business notes:** write your definitions (for example what counts as "revenue") in
`business_notes.md`. With several databases you can use `business_notes_erp.md`,
`business_notes_sales.md`, and so on.

---

## Step 4: Connect Claude

### Option A: Claude Desktop (simplest)

Claude Desktop starts the server itself. Open Claude Desktop → Settings → Developer →
Edit Config, and add (use your own paths; every `\` must be written `\\`):

```json
{
  "mcpServers": {
    "company-data": {
      "command": "C:\\mcp-server\\.venv\\Scripts\\python.exe",
      "args": ["C:\\mcp-server\\server.py"]
    }
  }
}
```

Restart Claude Desktop. The settings come from `.env` next to `server.py`.

### Option B: claude.ai in the browser

claude.ai needs a public **HTTPS** address that reaches this server.

1. Make a token: `python generate_token.py`, and put it in `.env` as `MCP_AUTH_TOKEN=...`
2. Start the server: `python server.py --http` (listens on `127.0.0.1:8000`).
3. Put HTTPS in front of it, for example a
   [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/)
   (no open ports needed) or a reverse proxy such as Caddy, pointing to
   `http://localhost:8000`.
4. In claude.ai → Settings → Connectors → **Add custom connector**:
   - URL: `https://your-address/mcp`
   - Sign-in: **No sign-in**
   - Request header: `authorization` = `Bearer <your token>`

`GET /health` answers `{"status":"ok"}` without a token, for uptime checks.

### Option C: Host it on Namecheap cPanel (for claude.ai)

The server runs on your hosting, next to your MySQL databases. No tunnel is needed, and
cPanel gives it HTTPS. You need **"Setup Python App"** in cPanel (Software section) with
**Python 3.10 or newer**.

**Easy way (3 steps):**

1. Double-click `release.bat`. It runs the tests and makes `release\mcp-server`.
2. Upload everything inside `release\mcp-server` with WinSCP to `/home/USER/mcp-server`.
3. cPanel → **Terminal**, run:

   ```bash
   bash ~/mcp-server/cpanel_setup.sh
   ```

   It asks for a subdomain name and which database to use, then creates the subdomain +
   HTTPS, a read-only MySQL user, the Python app, installs packages, writes `.env` and
   prints the URL and token for claude.ai (add it as in Option B, step 4).

To update later: run `release.bat`, upload again, and run the same command. It only
reinstalls packages and restarts.

**Manual way** (if the script fails):

1. **Read-only MySQL user.** cPanel → MySQL Databases → create a user (e.g. `reader`), then
   "Add User To Database" and tick **only SELECT** (and SHOW VIEW). Never use your main
   cPanel database user here.
2. **Subdomain + HTTPS.** cPanel → Domains → create `mcp.yourdomain.com`. Then cPanel →
   SSL/TLS Status → **Run AutoSSL**.
3. **Upload** with File Manager to a new folder **outside `public_html`**, e.g.
   `/home/USER/mcp-server`: `server.py`, `passenger_wsgi.py`, `requirements.txt`, and
   `business_notes.md` if you have one.
4. **Create the app.** cPanel → Setup Python App → Create Application:

   | Field | Value |
   |---|---|
   | Python version | the newest offered (at least 3.10) |
   | Application root | `mcp-server` |
   | Application URL | `mcp.yourdomain.com` (path empty) |
   | Application startup file | `passenger_wsgi.py` |
   | Application Entry point | `application` |
   | Passenger log file | `/home/USER/mcp-server/passenger.log` |

5. **Install packages.** On the app's page, under "Configuration files", add
   `requirements.txt` and click **Run Pip Install**.
6. **Make `.env`** in the `mcp-server` folder (File Manager → New File), permissions `600`:

   ```env
   DATABASE_URL=mysql+pymysql://USER_reader:PASSWORD@localhost:3306/USER_dbname
   MCP_AUTH_TOKEN=paste-a-token-from-python-generate_token.py
   SERVER_NAME=company-data
   ```

   For several databases use `DB_<NAME>_URL` lines instead (see Step 3). If the password
   has symbols, write `@` as `%40`, `#` as `%23`, `:` as `%3A`.
7. **Restart** the app (button on its page). Open `https://mcp.yourdomain.com/health` in a
   browser: it should show `{"status": "ok"}`.
8. **Add the connector** in claude.ai exactly as in Option B, step 4, with the URL
   `https://mcp.yourdomain.com/mcp`.

After changing `.env` or a file, click **Restart** again. The first request after a quiet
period takes a few seconds (cPanel starts the app on demand). Messages and errors are in
`passenger.log`; every query is in `queries.log`.

| Problem on cPanel | Fix |
|---|---|
| `503` `"server_misconfigured"` | A setting in `.env` is missing or wrong. The reason is in `passenger.log`. |
| `403 Forbidden` page when running queries | The host's firewall (ModSecurity) blocks requests containing SQL. Ask Namecheap support to disable ModSecurity for the subdomain. |
| Always `401`, log says `missing Authorization header` | Ask support to pass the `Authorization` header to Python apps. |
| App won't start / "Incomplete response" | Check `passenger.log`. Usually Run Pip Install again, or the Python version is below 3.10. |

---

## What Claude can do (tools)

| Tool | What it does |
|---|---|
| `get_database_info` | Database type, version, today's date and SQL tips |
| `list_tables` | Tables and views, with approximate row counts |
| `describe_table` | Columns, keys and 3 sample rows of a table |
| `run_query` | Runs one read-only `SELECT` |
| `get_business_notes` | Your definitions from `business_notes.md` |
| `list_databases` | Only with several databases: their names and descriptions |

---

## Problems and fixes

| You see | Fix |
|---|---|
| `Could not connect to the database` | Check host, port, user and password in `.env`, and that the database firewall allows this computer. |
| `Access denied` / `Login failed` / `ORA-01017` | Wrong user name or password. |
| `ORA-12514` | Wrong Oracle service name. |
| `DPY-3010` | Oracle 11g: see "Oracle 11g only" in step 1. |
| Oracle `list_tables` is empty | Set `ORACLE_SCHEMA` (or `DB_<NAME>_ORACLE_SCHEMA`) to the owner of the tables. |
| `Query rejected` | Only single `SELECT` queries are allowed. That's the protection working. |
| Query stopped after the time limit | Ask a narrower question, or raise `QUERY_TIMEOUT_SECONDS`. |
| Server doesn't appear in Claude Desktop | Check the JSON (`\\` in paths), fully restart Claude Desktop, and look in `%APPDATA%\Claude\logs\`. |
| claude.ai can't connect | The URL must be `https://.../mcp`, and the header `Bearer <token>`. |

Every query Claude ran is in `queries.log`.

---

## Tests

```powershell
.\.venv\Scripts\python create_sample_db.py
.\.venv\Scripts\python -m pytest
```
