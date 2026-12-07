#!/bin/bash
# One-command setup of the read-only MCP server on cPanel (Namecheap and similar).
#
#   bash ~/mcp-server/cpanel_setup.sh
#
# First run:  creates the subdomain + HTTPS, a read-only MySQL user, the Python app,
#             installs the packages, writes .env with a new token, and restarts the app.
# Later runs (.env already there): only reinstalls packages and restarts the app,
#             so after uploading new files with WinSCP just run it again.
#
# Uses cPanel's own command-line tools (uapi, cloudlinux-selector). Nothing secret is
# printed except the token at the end, which you paste into claude.ai.

set -euo pipefail

APP=mcp-server
APP_DIR="$HOME/$APP"
DB_USER_SUFFIX=mcpread

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  OK: %s\n' "$*"; }
die()  { printf '\n\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------- checks
[ -f "$APP_DIR/server.py" ] && [ -f "$APP_DIR/passenger_wsgi.py" ] && [ -f "$APP_DIR/requirements.txt" ] \
  || die "Upload server.py, passenger_wsgi.py and requirements.txt to $APP_DIR first."
command -v uapi >/dev/null || die "'uapi' not found: run this in cPanel -> Terminal."
command -v cloudlinux-selector >/dev/null \
  || die "'cloudlinux-selector' not found: this hosting has no 'Setup Python App'."

# Any python3 just for reading JSON (the app gets its own Python later).
PY=$(command -v python3 || ls /opt/alt/python3*/bin/python3 2>/dev/null | tail -n1 || true)
[ -n "$PY" ] || die "No python3 found on this server."

# Read a value from JSON on stdin: jget 'd["result"]["status"]'
jget() { "$PY" -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

# Run a uapi call and stop with cPanel's own message if it fails.
uapi_ok() {
  local out
  out=$(uapi --output=json "$@") || die "uapi $1 $2 failed."
  if [ "$(printf '%s' "$out" | jget 'd["result"]["status"]')" != "1" ]; then
    die "uapi $1 $2: $(printf '%s' "$out" | jget '"; ".join(d["result"].get("errors") or ["unknown error"])')"
  fi
  printf '%s' "$out"
}

CPUSER=$(whoami)

venv_python() { ls -d "$HOME/virtualenv/$APP"/*/bin/python 2>/dev/null | tail -n1 || true; }

install_packages() {
  local vpy; vpy=$(venv_python)
  [ -n "$vpy" ] || die "The Python app's virtual environment was not found."
  say "Installing packages (this can take a few minutes)..."
  "$vpy" -m pip install --quiet --upgrade pip >/dev/null 2>&1 || true
  "$vpy" -m pip install --quiet -r "$APP_DIR/requirements.txt" \
    || die "pip install failed. Run this script again; if it keeps failing, send the error."
  ok "packages installed"
}

restart_app() {
  say "Restarting the app..."
  cloudlinux-selector restart --json --interpreter=python --app-root="$APP" >/dev/null 2>&1 \
    || { mkdir -p "$APP_DIR/tmp"; touch "$APP_DIR/tmp/restart.txt"; }
  ok "restarted"
}

check_health() {
  local host=$1 body
  say "Checking https://$host/health ..."
  sleep 3
  body=$(curl -s -m 30 "https://$host/health" || true)
  if [ -z "$body" ]; then
    body=$(curl -sk -m 30 "https://$host/health" || true)   # certificate may still be coming
    [ -n "$body" ] && echo "  (HTTPS certificate not ready yet: AutoSSL can take up to an hour)"
  fi
  case "$body" in
    *'"ok"'*) ok "server answers: $body" ;;
    *) echo "  The server did not answer as expected yet:"
       echo "  ${body:-no answer}"
       echo "  Wait a minute and open https://$host/health in your browser."
       echo "  If it still fails, send the last lines of $APP_DIR/stderr.log" ;;
  esac

  # Over https a request without a token must get 401 (the login check), not 403
  # "https_required" (that would mean the server can't see the connection is HTTPS).
  body=$(curl -sk -m 30 -X POST "https://$host/mcp" || true)
  case "$body" in
    *https_required*)
      echo "  WARNING: the server does not recognise HTTPS on this hosting, so claude.ai"
      echo "  would be refused. Send this message to get it fixed." ;;
    *unauthorized*) ok "login check active over HTTPS (plain http:// is refused)" ;;
  esac
}

# ---------------------------------------------------------------- update mode
if [ -f "$APP_DIR/.env" ]; then
  say "Existing setup found (.env is there): updating only."
  install_packages
  restart_app
  HOST=$(cat "$APP_DIR/.mcp_host" 2>/dev/null || true)
  [ -n "$HOST" ] && check_health "$HOST"
  say "Done."
  exit 0
fi

# ---------------------------------------------------------------- 1. questions
MAIN_DOMAIN=$(uapi_ok DomainInfo list_domains | jget 'd["result"]["data"]["main_domain"]')
say "Main domain: $MAIN_DOMAIN"
read -r -p "Subdomain name for the server [mcp]: " SUB
SUB=${SUB:-mcp}
HOST="$SUB.$MAIN_DOMAIN"

DBS=$(uapi_ok Mysql list_databases | jget '"\n".join(x["database"] for x in d["result"]["data"])')
[ -n "$DBS" ] || die "No MySQL databases in this account. Create one first."
say "Your databases:"
i=0; while IFS= read -r db; do i=$((i+1)); echo "  $i) $db"; done <<< "$DBS"
read -r -p "Number of the database Claude should read: " N
[[ "$N" =~ ^[0-9]+$ ]] || die "Please type a number."
DB=$(sed -n "${N}p" <<< "$DBS")
[ -n "$DB" ] || die "No database number $N."

# ---------------------------------------------------------------- 2. subdomain + HTTPS
say "Subdomain $HOST ..."
if uapi --output=json DomainInfo list_domains | jget '"'"$HOST"'" in d["result"]["data"]["sub_domains"]' | grep -q True; then
  ok "already exists"
else
  uapi_ok SubDomain addsubdomain domain="$SUB" rootdomain="$MAIN_DOMAIN" dir="$HOST" >/dev/null
  ok "created"
fi
uapi --output=json SSL start_autossl_check >/dev/null 2>&1 || true
ok "HTTPS certificate requested (AutoSSL)"

# ---------------------------------------------------------------- 3. read-only MySQL user
DB_USER="${CPUSER}_${DB_USER_SUFFIX}"
DB_PASS=$("$PY" -c "import secrets,string; a=string.ascii_letters+string.digits; print(''.join(secrets.choice(a) for _ in range(32)))")
say "Read-only database user $DB_USER ..."
if uapi --output=json Mysql list_users | jget '"'"$DB_USER"'" in [u["user"] for u in d["result"]["data"]]' | grep -q True; then
  uapi_ok Mysql set_password user="$DB_USER" password="$DB_PASS" >/dev/null
  ok "already existed: new password set"
else
  uapi_ok Mysql create_user name="$DB_USER" password="$DB_PASS" >/dev/null
  ok "created"
fi
uapi --output=json Mysql revoke_access_to_database user="$DB_USER" database="$DB" >/dev/null 2>&1 || true
uapi_ok Mysql set_privileges_on_database user="$DB_USER" database="$DB" privileges="SELECT,SHOW VIEW" >/dev/null
ok "can only read $DB (SELECT, SHOW VIEW)"

# ---------------------------------------------------------------- 4. Python app
say "Python app ..."
if [ -n "$(venv_python)" ]; then
  ok "already exists"
else
  VERSION=$(cloudlinux-selector get --json --interpreter=python | jget '
max((v for v,i in d["available_versions"].items()
     if i.get("enabled", True) and tuple(map(int, v.split(".")[:2])) >= (3, 10)),
    key=lambda v: tuple(map(int, v.split("."))), default="")' )
  [ -n "$VERSION" ] || die "No Python 3.10 or newer offered. Ask Namecheap support to enable it."
  VERSION=$(cut -d. -f1,2 <<< "$VERSION")
  cp "$APP_DIR/passenger_wsgi.py" "$APP_DIR/.passenger_wsgi.keep"
  cloudlinux-selector create --json --interpreter=python --version="$VERSION" \
    --app-root="$APP" --domain="$HOST" --app-uri=/ \
    --startup-file=passenger_wsgi.py --entry-point=application >/dev/null \
    || die "Could not create the Python app."
  mv -f "$APP_DIR/.passenger_wsgi.keep" "$APP_DIR/passenger_wsgi.py"   # keep ours, not cPanel's sample
  ok "created with Python $VERSION"
fi

install_packages

# ---------------------------------------------------------------- 5. .env
say "Writing .env ..."
TOKEN=$("$(venv_python)" -c "import secrets; print(secrets.token_urlsafe(48))")
umask 077
cat > "$APP_DIR/.env" <<EOF
DATABASE_URL=mysql+pymysql://$DB_USER:$DB_PASS@localhost:3306/$DB
MCP_AUTH_TOKEN=$TOKEN
SERVER_NAME=company-data
EOF
chmod 600 "$APP_DIR/.env"
echo "$HOST" > "$APP_DIR/.mcp_host"
ok ".env written (permissions 600)"

restart_app
check_health "$HOST"

# ---------------------------------------------------------------- done
say "All done. Add the connector in claude.ai -> Settings -> Connectors -> Add custom connector:"
echo "  Server URL:      https://$HOST/mcp"
echo "  Sign-in method:  API key"
echo "  API key:         $TOKEN"
echo "  Send as:         Authorization: Bearer"
echo
echo "Keep the token secret: anyone who has it can read $DB."
echo "It is also saved in $APP_DIR/.env"
