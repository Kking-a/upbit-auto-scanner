"""Independent V17/V18 prospective paper comparison; no exchange orders or Telegram."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

os.environ["V17_STATE"] = "legacy_strategy_state.json"
import scanner as v
import v18
import research_v1 as research

BLOCKED = research.EXCLUDED_MARKETS | frozenset(research.STABLE)
STATUS = Path("legacy_strategy_status.json")

def now():
    return datetime.now(timezone.utc).isoformat()

def main():
    original_api = v.api
    original_telegram = v.telegram
    def filtered_api(path, **params):
        result = original_api(path, **params)
        if path == "market/all":
            return [row for row in result if row["market"] not in BLOCKED]
        return result
    def quiet(text):
        print(text)
    status = {"started_utc": now(), "completed": False,
              "mode": "paper_only", "strategies": ["V17_original", "V18_relaxed"],
              "scope": "original strategy liquidity shortlist, not full-market coverage",
              "state": str(v.STATE), "excluded_markets": sorted(BLOCKED)}
    v.api = filtered_api
    v.telegram = quiet
    try:
        state = v.load_state()
        for group in (state, v18.cohort(state)):
            archive = group.setdefault("excluded_archive", {})
            for m in list(group["open"]):
                if m in BLOCKED:
                    archive[m] = group["open"].pop(m)
        v.save(state)
        v18.run_scan()  # includes original V17 scan once, followed by V18
        state = v.load_state()
        status["completed"] = True
        status["counts"] = {
            name: {"scans": group["scans"], "open": len(group["open"]), "closed": len(group["closed"])}
            for name, group in (("V17_original", state), ("V18_relaxed", v18.cohort(state)))
        }
    except Exception as exc:
        status["error_type"] = type(exc).__name__
        raise
    finally:
        v.api = original_api
        v.telegram = original_telegram
        status["finished_utc"] = now()
        tmp = STATUS.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATUS)

if __name__ == "__main__":
    main()
