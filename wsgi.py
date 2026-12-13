"""
wsgi.py - Production WSGI Entry Point for RepostFlow.

Compatible with:
  - Waitress (Windows / Linux)
  - Gunicorn (Linux / VPS)
  - uWSGI

Usage:
  Windows:  python deploy/start_windows.py
  Linux:    gunicorn --workers 1 --threads 8 --bind 127.0.0.1:5000 wsgi:app
"""

import os
import sys
from pathlib import Path

# Ensure application root directory is on Python path
BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from app import create_app
from app.services.background import start_background_services

app = create_app()

start_background_services(app)

# Standard WSGI aliases
application = app

if __name__ == "__main__":
    from waitress import serve
    port = int(os.environ.get("PORT", 5000))
    print(f"\n  [RepostFlow Production WSGI] Serving on http://127.0.0.1:{port} (Waitress)\n")
    serve(app, host="127.0.0.1", port=port, threads=8, max_request_body_size=64 * 1024 ** 3)
