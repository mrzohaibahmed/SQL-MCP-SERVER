# Oracle ERP server: step-by-step setup

This connects claude.ai to your Oracle ERP, which runs inside your office.

```
claude.ai ──HTTPS──> Cloudflare ──tunnel──> office Windows PC ──office network──> Oracle ERP
                                            (MCP server)
```

- The MCP server runs on a **Windows PC in your office**.
- **Cloudflare Tunnel** gives it a fixed internet address, such as
  `https://erp-mcp.yourdomain.com`. The tunnel only connects **outwards** to Cloudflare:
  you do **not** open any port on your router or firewall, and Oracle stays private.
- Claude can only **read**. It cannot change anything in the ERP.

---

## What you need

| | |
|---|---|
| A Windows PC in the office | Windows 10/11 or Windows Server, switched on all the time, able to reach the Oracle server on the network. You need administrator rights on it. |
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

## Step 2: Install Python and the project on the office PC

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

## Step 3: Fill in `.env`

Open `C:\mcp-erp\.env` in Notepad. Delete what's there and put in (with the DBA's details):

```
DATABASE_URL=oracle+oracledb://CLAUDE_RO:PASSWORD@ORACLE-HOST:1521/?service_name=SERVICE_NAME
ORACLE_SCHEMA=ERP_OWNER
SERVER_NAME=erp-oracle
MAX_ROWS=200
QUERY_TIMEOUT_SECONDS=15
```

- If the password contains `@ : / ? # %` or spaces, convert it first:
  `.\.venv\Scripts\python -c "from urllib.parse import quote; print(quote('the-password', safe=''))"`
  and use the output in the URL.
- **Oracle 11g only:** also install Oracle Instant Client and add `ORACLE_THICK_MODE=1` and
  `ORACLE_CLIENT_LIB_DIR=C:\oracle\instantclient_23_6` (see README, section 2, "Oracle").
- Optional: `ALLOWED_TABLES=orders,customers,items` limits Claude to those tables.

Also edit **`business_notes.md`**: write down what your ERP terms mean (for example what
counts as "sales", which status means "cancelled"). Claude reads it before answering.

**Test the connection:**

```powershell
.\.venv\Scripts\python smoke_test.py "SELECT COUNT(*) FROM some_table"
```

You should see the server info and a row count. If you see an error, check the table in
"Problems and fixes" at the end.

---

## Step 4: Install the server as a background service

Open **PowerShell as administrator** (right-click → "Run as administrator"):

```powershell
cd C:\mcp-erp
powershell -ExecutionPolicy Bypass -File .\erp_service.ps1 install
```

This:

- creates a secret **token** in `.env` (if there is none yet);
- tests the Oracle connection again;
- registers a Windows task that starts the server **at every boot** (even when nobody is
  logged in) and **restarts it** automatically if it ever stops;
- starts it and checks that it answers.

The server only listens on `127.0.0.1` (this PC itself). Nothing else on the network can
reach it, only the Cloudflare tunnel you set up next.

---

## Step 5: Create the Cloudflare tunnel

1. Log in to <https://dash.cloudflare.com> → **Zero Trust** → **Networks** → **Tunnels** →
   **Create a tunnel**.
2. Choose **Cloudflared**, name it `erp-mcp`, and save.
3. Choose **Windows** (64-bit). Cloudflare shows:
   - a link to **download cloudflared**: download it and install it on the office PC;
   - a command like `cloudflared.exe service install eyJhIjoi...`: copy it, open
     **Command Prompt as administrator**, paste it and press Enter.
     This installs the tunnel as a Windows service that also starts at every boot.
4. Back in Cloudflare, the tunnel shows as **Healthy**. Click **Next**.
5. Add a **public hostname** (in newer dashboards: **published application route**):

   | Field | Value |
   |---|---|
   | Subdomain | `erp-mcp` |
   | Domain | your Cloudflare domain |
   | Path | (empty) |
   | Service type | `HTTP` |
   | URL | `localhost:8000` |

6. Save.

---

## Step 6: Test from outside the office

On your phone (using mobile data, not office Wi-Fi), open:

```
https://erp-mcp.yourdomain.com/health
```

You should see `{"status":"ok"}`. Or, on the office PC:

```powershell
.\.venv\Scripts\python check_endpoint.py https://erp-mcp.yourdomain.com
```

All four checks should say OK.

---

## Step 7: Add the connector in claude.ai

1. Get your token (PowerShell, in `C:\mcp-erp`):
   `powershell -ExecutionPolicy Bypass -File .\erp_service.ps1 token`
2. In claude.ai: **Settings → Connectors** (Team/Enterprise: an Owner opens
   **Organization settings → Connectors**) → **Add custom connector**.
3. **Name:** `ERP (Oracle)`. **URL:** `https://erp-mcp.yourdomain.com/mcp`
4. **Sign-in:** choose **No sign-in**.
5. **Request header:** name `authorization`, value `Bearer ` followed by the token
   (the word Bearer, one space, then the token). Mark it **Required**.
   If your screen shows a **Sign-in method** menu instead: choose **API key**, paste only
   the token, and set **Send as** to **Authorization: Bearer**.
6. Click **Add**. In a chat, open **+** → **Connectors** and switch on **ERP (Oracle)**.

Try: *"Using the ERP connector, show me the 10 largest customers by sales this year."*

---

## Everyday commands

Run in PowerShell in `C:\mcp-erp` (`stop`, `start` and `restart` need an administrator window):

| Command | What it does |
|---|---|
| `powershell -ExecutionPolicy Bypass -File .\erp_service.ps1 status` | Is it running? Shows the last log lines |
| `... .\erp_service.ps1 restart` | Restart (do this after editing `.env` or `business_notes.md`) |
| `... .\erp_service.ps1 stop` | Stop it (it starts again at the next boot) |
| `... .\erp_service.ps1 token` | Show the token |
| `... .\erp_service.ps1 uninstall` | Remove the background service |

**Logs** are in `C:\mcp-erp\logs\`:
- `erp-server.log`: server messages
- `erp-service.log`: one line each time it restarted itself
- `queries.log` (in `C:\mcp-erp`): every query Claude ran

**Change the token** (for example, if someone left the company): delete the
`MCP_AUTH_TOKEN=` line from `.env`, run `install` again (it makes a new one), then in
claude.ai remove the connector and add it again with the new token.

---

## Safety checklist

- [ ] The Oracle user `CLAUDE_RO` has only `CREATE SESSION` and `SELECT` (step 1, check part).
- [ ] The resource limits profile is on the user.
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
| `DPY-3010` | The database is Oracle 11g: see step 3, "Oracle 11g only". |
| `list_tables` shows nothing | Set `ORACLE_SCHEMA` to the schema that owns the tables, then `restart`. |
| `/health` works on the PC but not from outside | In Cloudflare, check that the tunnel is **Healthy** and the hostname points to `HTTP` `localhost:8000`. |
| claude.ai says it can't connect | The URL must end in `/mcp`. Check the `authorization` header is `Bearer <token>`. |
| Everything stopped after a Windows update | It starts by itself after a reboot. Run `status` to check. |
