"""Entry point for cPanel "Setup Python App" (Phusion Passenger).

In cPanel set "Application startup file" to passenger_wsgi.py and "Application Entry
point" to application. Settings come from the app's environment variables in cPanel or
from the .env file next to this file. See README, "Hosting on cPanel".
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from server import create_wsgi_app  # noqa: E402

application = create_wsgi_app()
