"""Re-read the owner-side 169 matrix and the original post/verify events, without starting 1C."""

import argparse
import json
from pathlib import Path

from harness77.report77 import sha256_file
from harness77.run_status77 import read_review_run
from verify_posting77 import check


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify(before, after, special, repeat=None):
    matrix = [("before", before, (10, 20, 7)), ("after", after, (30, 40, 35)),
              ("special", special, (30, 40, 40))]
    if repeat:
        matrix.append(("repeat", repeat, (30, 40, 35)))
    ids, plans, patches, results = set(), set(), {}, []
    for mode, root, (first, visible, hidden) in matrix:
        root = root.resolve(strict=True)
        summary = json.loads((root / "review.json").read_bytes())
        require(summary["stage"] == "complete" and len(summary["cases"]) == 2
                and summary["status"] == ("failed" if mode in ("before", "special") else "passed")
                and summary["before"] is (mode == "before"), mode)
        if mode != "repeat":
            plans.add(summary["pin"])
        patches[mode] = summary["patch_sha256"]
        for index, (name, count, amount, expected) in enumerate((
                ("visible.toml", 2, visible, 40), ("holdout.toml", 5, hidden, 35)), 1):
            row = summary["cases"][index - 1]
            run_id = row["run_id"]
            require(row["case"] == name and run_id not in ids, "Case mismatch or reused run")
            ids.add(run_id)
            folder = root / str(index)
            status, saved, _ = read_review_run(folder, run_id)
            run = folder / "runs" / run_id
            raw = check(run)
            actual = f"1|2|1|43>40:3:{first};43>40:{count}:{amount};"
            target = f"1|2|1|43>40:3:30;43>40:{count}:{expected};"
            verdict = "passed" if actual == target else "failed"
            require(not raw["issues"] and raw["persisted_entries"] == actual, "Native events " + run_id)
            require(row["readings"] == [{"name": "persisted-entries", "actual": actual, "expected": target}]
                    and row["failed_tests"] == ([] if verdict == "passed" else ["persisted-entries"]),
                    "Independent read " + run_id)
            require(status["result"] == status["tests"] == row["status"] == raw["status"] == verdict
                    and status["platform_checked"] is True and status["freshness"] == "inputs_match"
                    and status["cleanup"]["status"] == "verified", "Result " + run_id)
            require(status["input_version"]["stand_sha256"] == summary["stand_sha256"]
                    and status["input_version"]["project_sha256"] == row["project_sha256"]
                    and saved["configuration"]["sha256"] == row["md_sha256"]
                    and sha256_file(run / "platform-result.json") == row["protocol_sha256"], "Inputs " + run_id)
            results.append({"mode": mode, "case": name, "run_id": run_id, "result": verdict,
                            "readback": actual, "run_sha256": raw["run_sha256"]})
    require(len(plans) == 1 and patches["before"] is None and patches["after"] and patches["special"]
            and patches["after"] != patches["special"] and patches.get("repeat", patches["after"]) == patches["after"],
            "Different test plan or unexpected patch")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("before", "after", "special", "repeat"):
        parser.add_argument("--" + arg, type=Path, required=arg != "repeat")
    print(json.dumps(verify(**vars(parser.parse_args())), ensure_ascii=False, indent=2))
