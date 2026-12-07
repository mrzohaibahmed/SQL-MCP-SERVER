"""Generate a strong random bearer token for HTTP mode (MCP_AUTH_TOKEN).

    python generate_token.py            # prints a 64-character token
    python generate_token.py --env      # prints MCP_AUTH_TOKEN=<token>, ready for .env

The token comes from the operating system's cryptographic random generator
(secrets.token_urlsafe): 48 random bytes = 384 bits, URL-safe characters only,
so it can be pasted into headers, .env files and hosting dashboards without quoting.
Treat it like a password: anyone who has it can query the database.
"""

from __future__ import annotations

import argparse
import secrets

TOKEN_BYTES = 48  # -> 64 characters, well above the server's 32-character minimum


def generate_token(nbytes: int = TOKEN_BYTES) -> str:
    """Return a URL-safe random token from the OS CSPRNG."""
    return secrets.token_urlsafe(nbytes)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env", action="store_true",
                        help="print as MCP_AUTH_TOKEN=<token> for a .env file")
    args = parser.parse_args()
    token = generate_token()
    print(f"MCP_AUTH_TOKEN={token}" if args.env else token)


if __name__ == "__main__":
    main()
