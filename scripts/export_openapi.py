"""Export OpenAPI specs from the running services into docs/openapi/.

Run: ./venv/bin/python scripts/export_openapi.py
"""
import json
from pathlib import Path

import httpx

OUT = Path(__file__).resolve().parent.parent / "docs" / "openapi"
TARGETS = {"ops-api": "http://localhost:8000", "sim-admin": "http://localhost:8100", "order-service": "http://localhost:8001"}

if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for name, base in TARGETS.items():
        spec = httpx.get(f"{base}/openapi.json", timeout=10).json()
        (OUT / f"{name}.json").write_text(json.dumps(spec, indent=2))
        print(f"wrote docs/openapi/{name}.json ({len(spec['paths'])} paths)")
