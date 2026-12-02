#!/usr/bin/env python3
"""Generate separate credentials and provision a Chromium session via loopback CDP.
Run init as root; run browser as the dedicated kiosk user after Chromium starts.
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import stat
import time
from urllib.request import urlopen

ROOT = Path("/etc/printstash-viu")


def create(path):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if not stat.S_ISREG(path.lstat().st_mode) or len(path.read_text().strip()) < 32:
            raise SystemExit(f"Invalid existing credential: {path}")
        return
    with os.fdopen(fd, "w") as file:
        file.write(secrets.token_urlsafe(48) + "\n")


def init():
    ROOT.mkdir(mode=0o750, parents=True, exist_ok=True)
    for name in ("reader.secret", "browser.secret"):
        create(ROOT / name)
    print("Credentials generated; assign separate file access to the reader and kiosk accounts.")
    print("Configure matching VIU_RFID_READER_SECRET and VIU_RFID_BROWSER_SECRET in the backend.")


def browser(path, port):
    # websocket-client is required only for provisioning; close the debugging
    # socket by restarting Chromium in normal kiosk mode after provisioning is
    # NOT possible because sessionStorage belongs to the running tab.
    # Use the launcher's private debugging pipe instead of exposing a TCP port
    # to untrusted local users. This helper accepts an inherited pipe pair.
    import subprocess
    secret = path.read_text().strip()
    if len(secret) < 32:
        raise SystemExit("Invalid browser credential")
    # Playwright owns a private browser transport, not a public debug port.
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        chromium = p.chromium.launch(executable_path="/usr/bin/chromium",
                                     headless=False, args=["--kiosk", "--no-first-run"])
        context = chromium.new_context()
        page = context.new_page()
        page.add_init_script(script="(() => { if (location.origin === 'http://127.0.0.1:3000') {"
                             "sessionStorage.setItem('printstash.viu.kiosk','1');"
                             "sessionStorage.setItem('printstash.viu.rfidSecret'," + json.dumps(secret) + ");"
                             "} })();")
        page.goto("http://127.0.0.1:3000/login")
        # Keep the private transport alive for the browser lifetime.
        while chromium.is_connected() and not page.is_closed():
            page.wait_for_timeout(1000)
        chromium.close()


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    b = sub.add_parser("browser")
    b.add_argument("--secret-file", type=Path, default=ROOT / "browser.secret")
    args = parser.parse_args()
    if args.command == "init":
        init()
    else:
        browser(args.secret_file, None)


if __name__ == "__main__":
    main()
