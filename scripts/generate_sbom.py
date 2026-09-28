#!/usr/bin/env python3
from __future__ import annotations

import json
import re
from pathlib import Path


root = Path(__file__).resolve().parents[1]
lock = root / "backend" / "requirements.runtime.lock"
components = []
for line in lock.read_text(encoding="utf-8").splitlines():
    match = re.match(r"^([A-Za-z0-9_.-]+)==([^ ;\\]+)", line)
    if match:
        name, version = match.groups()
        components.append({"type": "library", "name": name, "version": version, "purl": f"pkg:pypi/{name.lower()}@{version}"})

document = {
    "bomFormat": "CycloneDX",
    "specVersion": "1.5",
    "version": 1,
    "metadata": {"component": {"type": "application", "name": "tidemark"}},
    "components": components,
}
print(json.dumps(document, ensure_ascii=False, indent=2))
