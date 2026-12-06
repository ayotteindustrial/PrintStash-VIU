#!/usr/bin/env python3
"""Replace managed VIU nodes while retaining custom nodes and logical link connections."""
import json
import sys
from pathlib import Path

old, new, output = map(Path, sys.argv[1:])
prior = json.loads(old.read_text())
managed = json.loads(new.read_text())
ids = {node["id"] for node in managed}
by_id = {node["id"]: node for node in prior}
for node in managed:
    previous = by_id.get(node["id"], {})
    if node["type"] in {"link in", "link out"} and previous.get("type") == node["type"]:
        node["links"] = previous.get("links", [])
result = [node for node in prior if node["id"] not in ids] + managed
output.write_text(json.dumps(result, indent=2) + "\n")
