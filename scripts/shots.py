"""Screenshot pages of the app with sample data, for App idea pull requests.

Run from a checkout's root:  python scripts/shots.py --out shots --prefix after --paths "/,/trips"
It starts the app on a throwaway SQLite database (fake model calls, no sign-in), adds a few sample cards,
and saves <prefix>-<page>.png for each path ("/" becomes <prefix>-.png).
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def seed(env: dict) -> None:
    code = r'''
from app.db import init_db, session_scope
from app.seed import seed, run_migrations
init_db()
with session_scope() as s:
    seed(s)
    run_migrations(s)
    try:
        from app.cos import cards
    except ImportError:
        cards = None
    if cards is not None:
        cards.propose(s, key="inciardi:sample", title="Inciardi's holiday shop is open at City Point, Brooklyn", kind="urgent",
                      area="inciardi", body="December 1-20, daily 11am-7pm. 10 new Winter prints.")
        cards.propose(s, key="races:sample", title="Chicago 2027 lottery results are expected Dec 8", kind="decision",
                      area="races", body="Payment is due Dec 15 if you're selected.")
        cards.propose(s, key="wallet:sample", title="Marriott Amex Offer: $200 back when you spend $450", kind="decision",
                      area="wallet", body="Targeted, so check your Amex Offers.")
        cards.propose(s, key="running:sample", title="Brooklyn Half 2027: the drawing is Jan 13", kind="fyi", area="running")
'''
    subprocess.run([sys.executable, "-c", code], env=env, check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--paths", default="/")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    port = free_port()
    db = os.path.join(tempfile.mkdtemp(), "shots.db")
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{db}", "LLM_FAKE": "1", "DEV_MODE": "1",
           "BASE_URL": f"http://127.0.0.1:{port}", "RESEND_API_KEY": "", "PYTHONPATH": os.getcwd()}
    seed(env)
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.5)
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            exe = os.environ.get("CHROMIUM_PATH")  # optional: a preinstalled Chromium
            browser = p.chromium.launch(**({"executable_path": exe} if exe else {}))
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            for path in [x.strip() for x in args.paths.split(",") if x.strip()][:4]:
                path = "/" + path.lstrip("/")
                page.goto(f"http://127.0.0.1:{port}{path}")
                page.wait_for_timeout(400)
                slug = path.strip("/").replace("/", "_")
                page.screenshot(path=os.path.join(args.out, f"{args.prefix}-{slug}.png"), full_page=False)
            browser.close()
    finally:
        server.terminate()


if __name__ == "__main__":
    main()
