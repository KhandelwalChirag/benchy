"""Run and check the single bundle produced by the Benchy composite action."""

from __future__ import annotations

import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
import subprocess
import sys


def main() -> int:
    report_path = Path(os.environ["BENCHY_HANDOFF_REPORT"])
    command = [
        sys.executable, "-I", "-m", "benchy", "handoff", "evaluate", "--json",
        "--repo", os.environ["BENCHY_REPO"], "--model", os.environ["BENCHY_MODEL"],
        "--max-usd", os.environ["BENCHY_MAX_USD"],
    ]
    benchmark = os.environ.get("BENCHY_BENCHMARK")
    if benchmark:
        command.extend(["--benchmark", benchmark])
    with report_path.open("x", encoding="utf-8") as output:
        subprocess.run(command, stdout=output, check=False)
    try:
        result = json.loads(report_path.read_text(encoding="utf-8"))
        run = result["run"]
        report = result["report"]["json"]
        denominator = report["denominator"]
        cost = report["cost"]
        bundle = Path(run["recovery"]["bundle"]["path"])
        max_usd = Decimal(os.environ["BENCHY_MAX_USD"])
        total_usd = Decimal(str(cost["total_usd"]))
        verified = (
            result.get("verify") == "OK"
            and (result.get("verification") or {}).get("ok") is True
            and bundle.is_absolute()
            and (bundle / "manifest.json").is_file()
        )
        ok = (
            run["status"] == "COMPLETED"
            and verified
            and int(denominator["passed"]) > 0
            and int(denominator["failed"]) == 0
            and (os.environ["BENCHY_FAIL_ON_EXCLUDED"] != "true" or int(denominator["excluded"]) == 0)
            and cost.get("total_cost_status", cost["cost_status"]) in {"KNOWN", "KNOWN_FREE"}
            and total_usd.is_finite() and max_usd.is_finite()
            and 0 <= total_usd <= max_usd
        )
        run_id = run["run_id"]
    except (KeyError, OSError, TypeError, ValueError, InvalidOperation) as exc:
        print(f"No usable Benchy measurement ({type(exc).__name__}); see {report_path.name}", file=sys.stderr)
        run_id = ""
        verified = ok = False

    bundle_path = str(bundle) if verified else ""
    values = {
        "run-id": run_id,
        "report-path": str(report_path),
        "bundle-path": bundle_path,
        "verdict": "PASS" if ok else "FAIL",
    }
    if any("\n" in value or "\r" in value for value in values.values()):
        print("Invalid CI output path or run ID", file=sys.stderr)
        return 1
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for name, value in values.items():
            output.write(f"{name}={value}\n")
    print(f"Benchy CI verdict: {values['verdict']}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
