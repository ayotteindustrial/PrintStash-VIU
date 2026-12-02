#!/usr/bin/env python3
"""Create student accounts and assign existing collections/printers using the API."""
import argparse
import csv
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
from urllib.request import Request, build_opener, ProxyHandler

BASE = "http://127.0.0.1:3000/api/v1"
OPENER = build_opener(ProxyHandler({}))


def call(method, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(BASE + path, method=method, headers=headers,
                      data=json.dumps(body).encode() if body is not None else None)
    with OPENER.open(request, timeout=15) as response:
        data = response.read()
        return json.loads(data) if data else None


def write_mapping(path, mapping):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".rfid-")
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(mapping, output, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("csv", type=Path)
    parser.add_argument("--admin", required=True)
    parser.add_argument("--collection", type=int, action="append", required=True)
    parser.add_argument("--printer", type=int, action="append", required=True)
    parser.add_argument("--mapping", type=Path, required=True,
                        help="Host-side RFID JSON map; must be mounted/readable at backend VIU_RFID_MAP")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    with args.csv.open(newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        if not {"username", "rfid_uid"} <= set(reader.fieldnames or []):
            parser.error("CSV requires username,rfid_uid; optional email,password")
        rows = list(reader)
    mapping = json.loads(args.mapping.read_text()) if args.mapping.exists() else {}
    if not isinstance(mapping, dict):
        parser.error("Invalid mapping JSON")
    seen_users, seen_cards = set(), set()
    for row in rows:
        name = row["username"].strip()
        uid = row["rfid_uid"].strip()
        if not 3 <= len(name) <= 128 or not re.fullmatch(r"[0-9]{1,20}", uid):
            parser.error("Invalid username or decimal UID")
        digest = hashlib.sha256(str(int(uid)).encode()).hexdigest()
        if name in seen_users or digest in seen_cards or mapping.get(digest, name) != name:
            parser.error("Duplicate username/card or card already assigned")
        if row.get("password") and not 8 <= len(row["password"]) <= 256:
            parser.error("Passwords must be 8-256 characters")
        seen_users.add(name)
        seen_cards.add(digest)
        row["username"], row["digest"] = name, digest
    print(f"{len(rows)} students; collections {args.collection}; printers {args.printer}")
    if not args.apply:
        print("Dry run: no accounts or mappings changed")
        return
    token = call("POST", "/auth/login", {"username": args.admin,
                 "password": getpass.getpass("Admin password: ")})["access_token"]
    try:
        users = {u["username"]: u for u in call("GET", "/admin/users", token=token)}
        for row in rows:
            user = users.get(row["username"])
            if user and (user["is_superuser"] or not user["is_active"]):
                raise SystemExit("Refusing to provision privileged/inactive account: " + row["username"])
        for cid in args.collection:
            call("GET", f"/collections/{cid}/permissions", token=token)
        for pid in args.printer:
            call("GET", f"/printers/{pid}/permissions", token=token)
        for row in rows:
            name = row["username"]
            user = users.get(name)
            if user is None:
                user = call("POST", "/admin/users", {
                    "username": name, "email": row.get("email") or None,
                    "password": row.get("password") or secrets.token_urlsafe(32),
                }, token)
            uid = user["id"]
            for cid in args.collection:
                call("PUT", f"/collections/{cid}/permissions/{uid}", {"role": "edit"}, token)
            for pid in args.printer:
                call("PUT", f"/printers/{pid}/permissions/{uid}", {"role": "print"}, token)
            # Preserve previous mappings until all grants for this user succeed.
            mapping[row["digest"]] = name
            write_mapping(args.mapping, mapping)
            print("Provisioned:", name)
    finally:
        call("POST", "/auth/logout", {}, token)


if __name__ == "__main__":
    main()
