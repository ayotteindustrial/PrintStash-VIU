#!/usr/bin/env python3
"""Default security hook: structured local log only, replace with site policy."""
import argparse
import json

parser = argparse.ArgumentParser()
parser.add_argument("bay", type=int, choices=[1, 3, 4])
parser.add_argument("user_id", type=int)
parser.add_argument("timestamp_ms", type=int)
args = parser.parse_args()
print(json.dumps({"event": "unauthorized_open", "printer_id": args.bay,
                  "user_id": args.user_id or None, "timestamp_ms": args.timestamp_ms}))
