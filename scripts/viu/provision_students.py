#!/usr/bin/env python3
"""Create student accounts and assign existing collections/printers using the API."""
import argparse
import csv
import getpass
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
    parser.add_argument("--registry", type=Path, required=True, help="Private student name registry")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    with args.csv.open(newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        if not {"name", "student_id"} <= set(reader.fieldnames or []):
            parser.error("CSV requires name,student_id")
        rows = list(reader)
    registry = json.loads(args.registry.read_text()) if args.registry.exists() else {}
    if not isinstance(registry, dict):
        parser.error("Invalid student registry")
    seen = set()
    for row in rows:
        student_id = (row["student_id"] or "").strip()
        name = (row["name"] or "").strip()
        if not re.fullmatch(r"[0-9]{3,128}", student_id) or "," not in name or not all(part.strip() for part in name.split(",", 1)):
            parser.error("Expected a numeric student ID and name in Lastname, Firstname format")
        if student_id in seen:
            parser.error("Duplicate student ID: " + student_id)
        seen.add(student_id)
        row["username"], row["name"] = student_id, name
    print(f"{len(rows)} students; collections {args.collection}; printers {args.printer}")
    if not args.apply:
        print("Dry run: no accounts or registry changed")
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
                    "username": name, "email": None,
                    "password": secrets.token_urlsafe(32),
                }, token)
            uid = user["id"]
            for cid in args.collection:
                call("PUT", f"/collections/{cid}/permissions/{uid}", {"role": "edit"}, token)
            for pid in args.printer:
                call("PUT", f"/printers/{pid}/permissions/{uid}", {"role": "print"}, token)
            registry[name] = row["name"]
            write_mapping(args.registry, registry)
            print("Provisioned:", name)
    finally:
        # The normal logout endpoint invalidates every admin session; leave the
        # short-lived API token in process memory only.
        token = None


if __name__ == "__main__":
    main()
