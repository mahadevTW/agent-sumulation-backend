"""Run every dashboard panel query through Grafana's /api/ds/query and report empty panels.

Run: ./venv/bin/python scripts/check_dashboards.py
"""
import sys
import time

import httpx

GRAFANA = "http://localhost:3000"


def main() -> int:
    c = httpx.Client(base_url=GRAFANA, timeout=20)
    now_ms = int(time.time() * 1000)
    empty, ok = [], 0
    for d in c.get("/api/search", params={"type": "dash-db"}).json():
        dash = c.get(f"/api/dashboards/uid/{d['uid']}").json()["dashboard"]
        for p in dash["panels"]:
            if p["type"] == "row":
                continue
            queries = []
            for t in p["targets"]:
                q = {"refId": t["refId"], "datasource": t["datasource"], "expr": t["expr"],
                     "intervalMs": 15000, "maxDataPoints": 200}
                if t["datasource"]["type"] == "loki":
                    q.update({"queryType": "range", "maxLines": 5})
                queries.append(q)
            r = c.post("/api/ds/query", json={"queries": queries, "from": str(now_ms - 600_000), "to": str(now_ms)})
            if r.status_code != 200:
                empty.append((dash["title"], p["title"], f"HTTP {r.status_code}: {r.text[:120]}"))
                continue
            rows = 0
            for res in r.json()["results"].values():
                if res.get("error"):
                    empty.append((dash["title"], p["title"], res["error"][:120]))
                for fr in res.get("frames", []):
                    vals = fr["data"]["values"]
                    rows += len(vals[0]) if vals else 0
            if rows:
                ok += 1
            elif not any(e[1] == p["title"] for e in empty):
                empty.append((dash["title"], p["title"], "no data"))
    print(f"panels with data: {ok}")
    for dash, panel, why in empty:
        print(f"  EMPTY  {dash} / {panel}: {why}")
    return 0 if not empty else 1


if __name__ == "__main__":
    sys.exit(main())
