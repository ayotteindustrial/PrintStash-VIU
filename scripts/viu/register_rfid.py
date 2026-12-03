#!/usr/bin/env python3
"""Associate one RFID card with an existing student account; admin use only."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import subprocess
from contextlib import contextmanager
import time


def load(path):
    if not path.exists():
        return {}
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise ValueError(f"Invalid registry: {path}")
    return value


def save(path, mapping):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".rfid-")
    try:
        with os.fdopen(fd, "w") as output:
            # Parent directory must be restricted to the administrator and
            # backend service group; preserve the group's read access.
            os.fchmod(output.fileno(), 0o640)
            json.dump(mapping, output, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        if path.exists():
            os.chown(tmp, -1, path.stat().st_gid)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def digest_uid(uid):
    if not re.fullmatch(r"[0-9]{1,20}", str(uid)):
        raise ValueError("Invalid RFID UID")
    return hashlib.sha256(str(int(uid)).encode()).hexdigest()


def scan():
    import RPi.GPIO as GPIO
    from mfrc522 import SimpleMFRC522

    reader = SimpleMFRC522()
    try:
        print("Remove any card from the reader.")
        deadline = time.monotonic() + 30
        absent_since = None
        while time.monotonic() < deadline:
            if reader.read_id_no_block() is None:
                absent_since = absent_since or time.monotonic()
                if time.monotonic() - absent_since >= 0.75:
                    break
            else:
                absent_since = None
            time.sleep(0.1)
        else:
            raise TimeoutError("Card was not removed")
        print("Scan student's card (30 seconds).")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            uid = reader.read_id_no_block()
            if uid is not None:
                return digest_uid(uid)
            time.sleep(0.1)
        raise TimeoutError("No card scanned")
    finally:
        GPIO.cleanup()


@contextmanager
def suspended_reader():
    service = "printstash-rfid.service"
    active = subprocess.run(
        ["systemctl", "is-active", "--quiet", service], check=False
    ).returncode == 0
    if active:
        subprocess.run(["systemctl", "stop", service], check=True)
    try:
        yield
    finally:
        if active:
            subprocess.run(["systemctl", "start", service], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=Path("/var/lib/printstash-viu/students/students.json"))
    parser.add_argument("--mapping", type=Path, default=Path("/var/lib/printstash-viu/rfid/rfid-users.json"))
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('Run as administrator using sudo')
    if not args.registry.is_file():
        parser.error("Student registry does not exist; provision students first")
    registry = load(args.registry)
    # Serialize registration before suspending the hardware reader.
    lock_path = args.mapping.with_name(args.mapping.name + ".lock")
    with lock_path.open("a") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        with suspended_reader():
            registration_loop(args, registry)


def registration_loop(args, registry):
    mapping = load(args.mapping)
    while True:
        sid = input("Student ID (blank to finish): ").strip()
        if not sid:
            break
        if sid not in registry:
            print("Student not found.")
            continue
        old = [key for key, owner in mapping.items() if owner == sid]
        print(f"{registry[sid]} ({sid}) — {'registered' if old else 'no card'}")
        action = input("[r]egister/replace, re[v]oke, [s]kip: ").strip().lower()
        if action not in {"r", "v"}:
            continue
        try:
            if action == "r":
                digest = scan()
                owner = mapping.get(digest)
                if owner is not None and owner != sid:
                    print("Card is already registered to another student.")
                    continue
            if input("Confirm change? [y/N]: ").strip().lower() != "y":
                continue
            updated = {key: owner for key, owner in mapping.items() if owner != sid}
            if action == "r":
                updated[digest] = sid
            save(args.mapping, updated)
            mapping = updated
            print("Card registered." if action == "r" else "Card revoked.")
        except (TimeoutError, ValueError, OSError) as exc:
            print(f"Registration failed: {exc}")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nRegistration ended.")
