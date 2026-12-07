# Deploying the MCP server on Namecheap cPanel

This guide puts the read-only MCP server on your cPanel hosting and connects it to
claude.ai. Claude can then read your MySQL/MariaDB databases. It can never change them.

Time needed: about 15 minutes.

---

## Before you start

You need:

- **On your computer:** this project folder, with its `.venv` installed (README, Step 1),
  and **WinSCP**, connected to your hosting.
- **In cPanel:**
  - **Setup Python App** (Software section), offering **Python 3.10 or newer**.
  - **Terminal** (Advanced section).
  - At least one MySQL database with your data.
- **A claude.ai account** that can add custom connectors.

---

## Step 1: Make the release files (on your computer)

Double-click **`release.bat`** in the project folder.

- It runs all tests first. If any test fails it shows **TESTS FAILED** and stops.
- If all pass, it creates the folder `release\mcp-server` containing:

  | File | What it is |
  |---|---|
  | `server.py` | The MCP server |
  | `passenger_wsgi.py` | The file cPanel starts |
  | `requirements.txt` | The Python packages to install |
  | `cpanel_setup.sh` | The one-command setup script |
  | `business_notes.md` | Your business definitions for Claude (money in PKR, etc.) |

Your `.env` (passwords) is **never** copied. A new one is made on the server.

---

## Step 2: Upload with WinSCP

1. In WinSCP, open your home folder on the server: `/home/YOUR_CPANEL_USER/`.
2. Create a folder named **`mcp-server`** there. It must **not** be inside
   `public_html`.
3. Upload **everything inside** `release\mcp-server` into `/home/YOUR_CPANEL_USER/mcp-server/`.

---

## Step 3: Run the setup (in cPanel)

1. cPanel → **Terminal** (accept the warning if it shows one).
2. Type this and press **Enter**:

   ```bash
   bash ~/mcp-server/cpanel_setup.sh
   ```

3. Answer the two questions:

   ```
   Main domain: yourdomain.com
   Subdomain name for the server [mcp]:
   ```
   Press **Enter** to use `mcp`, which gives `mcp.yourdomain.com`. Or type another name,
   such as `data`, and press Enter. Type only the name, not the whole address.

   ```
   Your databases:
     1) cpuser_shop
     2) cpuser_blog
   Number of the database Claude should read:
   ```
   Type the **number** and press **Enter**.

4. Wait. The script now does everything else on its own:
   - creates the subdomain and asks for its HTTPS certificate
   - creates a MySQL user that can **only read** that database, with a random password
   - creates the Python app with the newest Python version that is at least 3.10
   - installs the packages (takes a few minutes)
   - writes `.env` with a new secret token (permissions 600)
   - restarts the app and checks that it answers

5. At the end it shows:

   ```
   All done. Add the connector in claude.ai -> Settings -> Connectors -> Add custom connector:
     Server URL:      https://mcp.yourdomain.com/mcp
     Sign-in method:  API key
     API key:         xxxxxxxx...
     Send as:         Authorization: Bearer
   ```

   Copy these three values. **Keep the token secret.** Anyone who has it can read the
   database. It is also saved in `~/mcp-server/.env`.

If it says the HTTPS certificate is not ready yet, wait (it can take up to an hour). Then
open `https://mcp.yourdomain.com/health` in your browser. It must show `{"status": "ok"}`.

---

## Step 4: Connect claude.ai

1. claude.ai → **Settings → Connectors → Add custom connector**.
2. Fill in:
   - **Name:** anything, e.g. `Company data`
   - **Server URL:** `https://mcp.yourdomain.com/mcp`
   - **Sign-in method:** API key
   - **API key:** paste only the token (without the word `Bearer`)
   - **Send as:** Authorization: Bearer
   - **Other options:** leave empty
3. Save.
4. Open a **new chat** → click **+** → **Connectors** → switch your connector **on**.
5. Ask: *"List the tables"*. Claude should answer with your tables.

The deployment is done.

---

## Updating later

When you change the code or `business_notes.md`:

1. Double-click `release.bat`.
2. Upload the files again with WinSCP (overwrite).
3. In cPanel → Terminal, run the same command:

   ```bash
   bash ~/mcp-server/cpanel_setup.sh
   ```

   Because `.env` already exists, it only reinstalls packages and restarts the app. Your
   token stays the same, so claude.ai needs no change.

---

## Starting over

To redo the full setup (for example to choose a different database):

1. In File Manager, delete `~/mcp-server/.env`.
2. Run `bash ~/mcp-server/cpanel_setup.sh` again.

This creates a **new token**, so update the header in your claude.ai connector.

---

## Problems and fixes

| You see | What to do |
|---|---|
| `ERROR: Upload server.py, passenger_wsgi.py ...` | The files are not in `~/mcp-server`. Check the folder name and upload again. |
| `ERROR: 'cloudlinux-selector' not found` | Your plan has no "Setup Python App". Ask Namecheap support. |
| `ERROR: No Python 3.10 or newer offered` | Ask Namecheap support to enable Python 3.10+ in Setup Python App. |
| `ERROR: pip install failed` | Run the command again. If it keeps failing, send the error. |
| `/health` shows `503 server_misconfigured` | A setting in `.env` is wrong. The reason is in `~/mcp-server/stderr.log`. |
| `403` with `"https_required"` | The URL starts with `http://`. Use `https://`. If the token was ever sent over `http://`, make a new one: delete `.env` and run the setup again (see "Starting over"). If the URL already starts with `https://`, send me the error. |
| `403 Forbidden` page when Claude runs a query | Namecheap's firewall (ModSecurity) blocks SQL in requests. Ask support to disable ModSecurity for your subdomain. |
| claude.ai says it can't connect, or the log shows `401` | Check the URL ends in `/mcp` and the API key is exactly the token, sent as "Authorization: Bearer". If it is correct, ask support to pass the `Authorization` header to Python apps. |
| The first answer is slow | Normal: cPanel starts the app on demand after a quiet period. |

**Logs** are in File Manager → `mcp-server`:

- `stderr.log` holds server messages and errors.
- `queries.log` records every query Claude ran.

For other problems, send the red `ERROR` line from Terminal, or the last lines of
`stderr.log`.

---

## Manual setup (only if the script fails)

Do these in cPanel instead of Step 3, then continue with Step 4.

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

   For several databases use `DB_<NAME>_URL` lines instead (see README, Step 3). If the password
   has symbols, write `@` as `%40`, `#` as `%23`, `:` as `%3A`.
7. **Restart** the app (button on its page). Open `https://mcp.yourdomain.com/health` in a
   browser: it should show `{"status": "ok"}`.
8. **Add the connector** in claude.ai as in Step 4 above.

---

## Security summary

- Claude can only run single `SELECT` queries. Anything else is rejected before it reaches
  the database. Functions that could slow down or block the live website (`SLEEP`,
  `BENCHMARK`, `GET_LOCK`, `FOR SHARE`) are blocked too.
- Each query stops after 30 seconds and returns at most 500 rows.
- The database user can only **read** (SELECT, SHOW VIEW), on one database only.
- Every request needs the secret token. Plain `http://` is refused, so the token only
  travels over HTTPS.
- `.env` is outside `public_html` with permissions 600, so it can't be opened from the web.
