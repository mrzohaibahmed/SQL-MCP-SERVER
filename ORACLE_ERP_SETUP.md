# Company data server: step-by-step setup

This connects claude.ai to **all your databases through one connector**: the Oracle ERP
inside your office, and the MySQL and MariaDB databases on your Namecheap hosting.

```
                                                          ┌──office network──> Oracle ERP
claude.ai ──HTTPS──> Cloudflare ──tunnel──> office PC ────┼──internet────────> MySQL   (Namecheap)
                                            (MCP server)  └──internet────────> MariaDB (Namecheap)
```

- The MCP server runs on a **Windows PC in your office**, and talks to all the databases.
- **Cloudflare Tunnel** gives it a fixed internet address, such as
  `https://data-mcp.yourdomain.com`. The tunnel only connects **outwards** to Cloudflare:
  you do **not** open any port on your router or firewall, and Oracle stays private.
- Claude can only **read**. It cannot change anything in any database.
- In claude.ai you add **one connector**. Claude sees the databases by name (`erp`,
  `sales`, `web`) and picks the right one for each question.

---

## What you need

| | |
|---|---|
| A Windows PC in the office | Windows 10/11 or Windows Server, switched on all the time, able to reach the Oracle server on the network. You need administrator rights on it. |
| Your office's public IP address | Ideally a **fixed** one (ask your internet provider or IT). Namecheap only lets this IP reach your MySQL databases (step 2). |
| Your DBA (Oracle administrator) | To create a read-only Oracle user (step 1). |
| A free Cloudflare account | <https://dash.cloudflare.com/sign-up> |
| A domain on Cloudflare | **Easiest:** buy a cheap new domain (about $10/year) directly in Cloudflare (Domain Registration → Register Domains). Your Namecheap domain, website, email and cPanel apps stay untouched. |

---

## Step 1: The DBA creates a read-only Oracle user

Give your DBA the file **`oracle_readonly_user.sql`**. It creates:

- a user `CLAUDE_RO` that can only log in and read the tables you choose;
- limits on that user (CPU time per query, data read per query, number of sessions), so
  Claude can never slow down the ERP.

Ask the DBA to fill in the schema name and password, choose the tables, run it on a
**test copy** first, then on production, and send you:

- user name and password
- host (IP or name of the Oracle server), port (usually `1521`) and **service name**
- the schema that owns the ERP tables (for example `APPS` or `ERP_OWNER`)
- the Oracle version (12c, 19c, ... or 11g)

---

## Step 2: Let the office reach the Namecheap databases

**a. Create a read-only MySQL user** (cPanel → **MySQL Databases**):

- Under "Add New User", create `claude_ro` with a strong password. cPanel adds your account
  name in front, for example `myacct_claude_ro`.
- Under "Add User To Database", add this user to **each** database Claude may read, with
  **only SELECT** ticked.

**b. Allow your office IP** (cPanel → **Remote MySQL**):

- On the office PC, find its public IP: open <https://api.ipify.org> in a browser.
- In cPanel → Remote MySQL, add that IP and save.

**c. Note the server name:** for the database address, use your domain (for example
`yourdomain.com`) and port `3306`.

If the connection test in step 4 fails with `Can't connect to MySQL server`, ask Namecheap
support: *"Please allow remote MySQL connections on port 3306 from IP x.x.x.x."*

If your office IP changes, update it in Remote MySQL. Until you do, the Namecheap
databases stop working in Claude, but the ERP keeps working.

---

## Step 3: Install Python and the project on the office PC

1. Download **Python 3.12** (Windows installer, 64-bit) from <https://www.python.org/downloads/>.
   In the installer, tick **"Add python.exe to PATH"**.
2. Copy the project folder to the PC, for example to `C:\mcp-erp`. You need:
   `server.py`, `erp_service.ps1`, `smoke_test.py`, `generate_token.py`, `check_endpoint.py`,
   `requirements.txt`, `business_notes.md`, `.env.example`.
3. Open **PowerShell** in that folder and run:

   ```powershell
   cd C:\mcp-erp
   py -3.12 -m venv .venv
   .\.venv\Scripts\python -m pip install --upgrade pip
   .\.venv\Scripts\python -m pip install -r requirements.txt
   copy .env.example .env
   ```

4. **Stop the PC from sleeping:** Settings → System → Power → Screen and sleep → set
   "When plugged in, put my device to sleep after" to **Never**.

---

## Step 4: Fill in `.env`

Open `C:\mcp-erp\.env` in Notepad. Delete what's there and put in one block per database
(with the DBA's details for Oracle, and the cPanel details for MySQL and MariaDB):

```
# Oracle ERP (office)
DB_ERP_URL=oracle+oracledb://CLAUDE_RO:PASSWORD@ORACLE-HOST:1521/?service_name=SERVICE_NAME
DB_ERP_ORACLE_SCHEMA=ERP_OWNER
DB_ERP_DESCRIPTION=Oracle ERP: finance, purchasing, inventory, sales orders

# MySQL (Namecheap)
DB_SALES_URL=mysql+pymysql://myacct_claude_ro:PASSWORD@yourdomain.com:3306/myacct_sales
DB_SALES_DESCRIPTION=Website shop: customers, orders, products

# MariaDB (Namecheap)
DB_WEB_URL=mariadb+pymysql://myacct_claude_ro:PASSWORD@yourdomain.com:3306/myacct_web
DB_WEB_DESCRIPTION=Website content and visitors

# Shared settings
SERVER_NAME=company-data
MAX_ROWS=200
QUERY_TIMEOUT_SECONDS=15
```

- **The name after `DB_`** (`ERP`, `SALES`, `WEB`) is what Claude sees. Use short, clear
  names. **The description** tells Claude what is inside, so write it well.
- **To add another database later:** add its `DB_<NAME>_URL` and `DB_<NAME>_DESCRIPTION`
  lines, then run `erp_service.ps1 restart`.
- **Encryption:** the MySQL/MariaDB connections are encrypted automatically when Namecheap's
  database supports it. To refuse unencrypted connections, add `?ssl_check_hostname=false`
  at the end of their URLs (if the test then fails, Namecheap doesn't support it: remove it).

- If the password contains `@ : / ? # %` or spaces, convert it first:
  `.\.venv\Scripts\python -c "from urllib.parse import quote; print(quote('the-password', safe=''))"`
  and use the output in the URL.
- **Oracle 11g only:** also install Oracle Instant Client and add `ORACLE_THICK_MODE=1` and
  `ORACLE_CLIENT_LIB_DIR=C:\oracle\instantclient_23_6` (see README, section 2, "Oracle").
- Optional: `DB_SALES_ALLOWED_TABLES=orders,customers,products` limits Claude to those
  tables of that database.

**Business notes, one file per database**, in `C:\mcp-erp`: `business_notes_erp.md`,
`business_notes_sales.md`, `business_notes_web.md`. Write down what your terms mean (for
example what counts as "sales", which status means "cancelled"). Claude reads them before
answering. A database without its own file uses `business_notes.md`.

**Test the connections:**

```powershell
.\.venv\Scripts\python smoke_test.py
```

You should see the 3 databases listed, with server info for each. If one shows `(ERROR)`,
check the table in "Problems and fixes" at the end.

---

## Step 5: Install the server as a background service

Open **PowerShell as administrator** (right-click → "Run as administrator"):

```powershell
cd C:\mcp-erp
powershell -ExecutionPolicy Bypass -File .\erp_service.ps1 install
```

This:

- creates a secret **token** in `.env` (if there is none yet);
- tests every database connection again;
- registers a Windows task that starts the server **at every boot** (even when nobody is
  logged in) and **restarts it** automatically if it ever stops;
- starts it and checks that it answers.

The server only listens on `127.0.0.1` (this PC itself). Nothing else on the network can
reach it, only the Cloudflare tunnel you set up next.

---

## Step 6: Create the Cloudflare tunnel

1. Log in to <https://dash.cloudflare.com> → **Zero Trust** → **Networks** → **Tunnels** →
   **Create a tunnel**.
2. Choose **Cloudflared**, name it `company-data`, and save.
3. Choose **Windows** (64-bit). Cloudflare shows:
   - a link to **download cloudflared**: download it and install it on the office PC;
   - a command like `cloudflared.exe service install eyJhIjoi...`: copy it, open
     **Command Prompt as administrator**, paste it and press Enter.
     This installs the tunnel as a Windows service that also starts at every boot.
4. Back in Cloudflare, the tunnel shows as **Healthy**. Click **Next**.
5. Add a **public hostname** (in newer dashboards: **published application route**):

   | Field | Value |
   |---|---|
   | Subdomain | `data-mcp` |
   | Domain | your Cloudflare domain |
   | Path | (empty) |
   | Service type | `HTTP` |
   | URL | `localhost:8000` |

6. Save.

---

## Step 7: Test from outside the office

On your phone (using mobile data, not office Wi-Fi), open:

```
https://data-mcp.yourdomain.com/health
```

You should see `{"status":"ok"}`. Or, on the office PC:

```powershell
.\.venv\Scripts\python check_endpoint.py https://data-mcp.yourdomain.com
```

All four checks should say OK.

---

## Step 8: Add the connector in claude.ai

1. Get your token (PowerShell, in `C:\mcp-erp`):
   `powershell -ExecutionPolicy Bypass -File .\erp_service.ps1 token`
2. In claude.ai: **Settings → Connectors** (Team/Enterprise: an Owner opens
   **Organization settings → Connectors**) → **Add custom connector**.
3. **Name:** `Company data`. **URL:** `https://data-mcp.yourdomain.com/mcp`
4. **Sign-in:** choose **No sign-in**.
5. **Request header:** name `authorization`, value `Bearer ` followed by the token
   (the word Bearer, one space, then the token). Mark it **Required**.
   If your screen shows a **Sign-in method** menu instead: choose **API key**, paste only
   the token, and set **Send as** to **Authorization: Bearer**.
6. Click **Add**. In a chat, open **+** → **Connectors** and switch on **Company data**.

Try:
- *"Show me the 10 largest customers in the ERP by sales this year."*
- *"Compare this month's ERP sales orders with website orders."* (Claude queries both
  databases and combines the results.)

---

## Everyday commands

Run in PowerShell in `C:\mcp-erp` (`stop`, `start` and `restart` need an administrator window):

| Command | What it does |
|---|---|
| `powershell -ExecutionPolicy Bypass -File .\erp_service.ps1 status` | Is it running? Shows the last log lines |
| `... .\erp_service.ps1 restart` | Restart (do this after editing `.env`, for example to add a database) |
| `... .\erp_service.ps1 stop` | Stop it (it starts again at the next boot) |
| `... .\erp_service.ps1 token` | Show the token |
| `... .\erp_service.ps1 uninstall` | Remove the background service |

**Logs** are in `C:\mcp-erp\logs\`:
- `erp-server.log`: server messages
- `erp-service.log`: one line each time it restarted itself
- `queries.log` (in `C:\mcp-erp`): every query Claude ran, with the database name

**Change the token** (for example, if someone left the company): delete the
`MCP_AUTH_TOKEN=` line from `.env`, run `install` again (it makes a new one), then in
claude.ai remove the connector and add it again with the new token.

---

## Safety checklist

- [ ] The Oracle user `CLAUDE_RO` has only `CREATE SESSION` and `SELECT` (step 1, check part).
- [ ] The MySQL user `claude_ro` has only **SELECT** on each database (step 2).
- [ ] Remote MySQL allows only your office IP, not `%` (anyone).
- [ ] The resource limits profile is on the Oracle user.
- [ ] Sensitive tables (payroll, bank details, passwords, personal data) are **not** granted.
- [ ] Tested on a test copy of the ERP first.
- [ ] `.env` is only on the office PC. Never email it or put it in a shared folder.
- [ ] Your company agrees that ERP data may be sent to Claude.

---

## Problems and fixes

| You see | Fix |
|---|---|
| `ORA-01017` | Wrong user name or password (Oracle passwords are case-sensitive). |
| `ORA-12514` or `DPY-6001` | Wrong service name. Ask the DBA for it. |
| `ORA-12541`, `DPY-6005` or a timeout | The PC can't reach the Oracle server: check host and port, and that the office firewall allows this PC to reach port 1521. |
| `ORA-00942: table or view does not exist` | The table isn't granted to `CLAUDE_RO`, or `ORACLE_SCHEMA` is wrong. |
| `ORA-02393` or `ORA-02395` | The query hit the DBA's resource limit. Claude will narrow the question; that's the limit working. |
| `DPY-3010` | The database is Oracle 11g: see step 4, "Oracle 11g only". |
| ERP `list_tables` shows nothing | Set `DB_ERP_ORACLE_SCHEMA` to the schema that owns the tables, then `restart`. |
| MySQL `Can't connect to MySQL server` / `(2003, ...)` | Namecheap doesn't accept the connection: check Remote MySQL has your **current** office IP (<https://api.ipify.org>), then ask Namecheap support to allow remote MySQL from it. |
| MySQL `Access denied` / `(1045, ...)` | Wrong user or password (remember the `myacct_` prefix), or the IP isn't in Remote MySQL. |
| MySQL `(1142, ... command denied)` | The user lacks SELECT on that table: fix it in cPanel → MySQL Databases. |
| `Unknown database 'xyz'` in Claude | Claude used a wrong name. The names are the `DB_<NAME>_URL` names, lower-cased. |
| One database fails, the others work | Normal: each database is separate. Fix that database's line in `.env`, then `restart`. |
| `/health` works on the PC but not from outside | In Cloudflare, check that the tunnel is **Healthy** and the hostname points to `HTTP` `localhost:8000`. |
| claude.ai says it can't connect | The URL must end in `/mcp`. Check the `authorization` header is `Bearer <token>`. |
| Everything stopped after a Windows update | It starts by itself after a reboot. Run `status` to check. |
