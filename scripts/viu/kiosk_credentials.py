#!/usr/bin/env python3
"""Native Chromium kiosk launcher using a local, managed extension.
No Playwright, browser debugging port or persistent helper process required.
"""
import argparse
import json
import os
from pathlib import Path
import pwd
import secrets
import stat
import subprocess
import time
from urllib.request import build_opener, ProxyHandler

ROOT = Path("/etc/printstash-viu")
ORIGIN = "http://127.0.0.1:3000"
OPENER = build_opener(ProxyHandler({}))


def create(path, group=None):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        if not stat.S_ISREG(path.lstat().st_mode) or len(path.read_text().strip()) < 32:
            raise SystemExit(f"Invalid existing credential: {path}")
    else:
        with os.fdopen(fd, "w") as file:
            file.write(secrets.token_urlsafe(48) + "\n")
    os.chown(path, 0, group if group is not None else 0)
    os.chmod(path, 0o640 if group is not None else 0o600)


def init():
    if os.geteuid() != 0:
        raise SystemExit("Run init as root")
    ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
    os.chown(ROOT, 0, 0)
    os.chmod(ROOT, 0o755)
    create(ROOT / "reader.secret", pwd.getpwnam("printstash-rfid").pw_gid)
    create(ROOT / "browser.secret", pwd.getpwnam("kiosk").pw_gid)
    create(ROOT / "automation.secret")
    create(ROOT / "interlock.secret")
    print("Credentials installed.")


def browser(path):
    secret = path.read_text().strip()
    if len(secret) < 32:
        raise SystemExit("Invalid browser credential")
    # Inject the credential only into the dedicated localhost origin, using
    # an unpacked extension stored in a private temporary profile.
    import tempfile
    while True:
        try:
            with OPENER.open(ORIGIN + "/api/v1/auth/providers", timeout=3) as response:
                if response.status == 200:
                    break
        except OSError:
            time.sleep(1)
    with tempfile.TemporaryDirectory(prefix="printstash-kiosk-") as profile:
        extension = Path(profile) / "bootstrap"
        extension.mkdir(mode=0o700)
        (extension / "manifest.json").write_text(json.dumps({
            "manifest_version": 3, "name": "VIU kiosk bootstrap", "version": "1.0",
            "content_scripts": [{
                "matches": ["http://127.0.0.1/*"],
                "js": ["bootstrap.js"], "run_at": "document_start",
                "world": "MAIN",
            }],
        }))
        (extension / "bootstrap.js").write_text(
            "if (location.origin === 'http://127.0.0.1:3000') {"
            "sessionStorage.setItem('printstash.viu.kiosk','1');"
            "sessionStorage.setItem('printstash.viu.rfidSecret'," + json.dumps(secret) + ");}"
        )
        subprocess.run([
            "/usr/bin/chromium", "--kiosk", "--password-store=basic",
            "--no-first-run", "--disable-session-crashed-bubble",
            "--user-data-dir=" + profile,
            "--disable-extensions-except=" + str(extension),
            "--load-extension=" + str(extension),
            ORIGIN + "/login",
        ], check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    b = sub.add_parser("browser")
    b.add_argument("--secret-file", type=Path, default=ROOT / "browser.secret")
    args = parser.parse_args()
    if args.command == "init":
        init()
    else:
        browser(args.secret_file)


if __name__ == "__main__":
    main()
