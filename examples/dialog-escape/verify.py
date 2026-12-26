"""Check the recorded native protocol and emit a portable summary without local paths."""
import argparse
import hashlib
import json
from pathlib import Path

from prepare import steps


def check(ok, label):
    if not ok:
        raise ValueError(label)


def verify(folder):
    run = json.loads((folder / "run.json").read_text("utf-8"))
    project = run["inputs"]["project_id"]
    case = project.removeprefix("dialog-")
    check(project.startswith("dialog-") and run["platform_checked"] and run["shutdown"]["cleanup_verified"]
          and run["platform"]["backend"] == "native" and run["platform"]["platform_version"] == "7.70.027", case)
    payload = (folder / "platform-result.json").read_bytes()
    check(hashlib.sha256(payload).hexdigest() == run["platform_protocol"]["sha256"], case + " protocol")
    records, = [op["steps"] for op in json.loads(payload)["operations"] if op["name"] == "result"]
    summary = {"run_id": run["run_id"], "status": run["status"], "steps": len(records), "cleanup_verified": True}
    if case == "wrong-title":
        check(run["status"] == "failed" and run["exit_code"] == 1 and len(records) == 2
              and records[1]["status"] == "failed" and records[1]["answer"].get("refused")
              and not records[1]["answer"].get("requested"), case)
        return case, dict(summary, key_sent=False)
    escape, filled = case.startswith("escape-"), case.endswith("-filled")
    expected = steps(escape, filled)
    check(run["status"] == "passed" and run["exit_code"] == 0 and len(records) == len(expected), case)
    for step, item in zip(expected, records):
        where = case + " step " + str(item["index"])
        check(item["status"] == "passed" and item["target"] == step[item["kind"]], where)
        if item["kind"] != "dialog":
            continue
        answer = item["answer"]
        check(answer["requested"] and item["form_open"], where)
        if "text" in step:
            check(item["text"] == step["text"], where)
        if "key" in step:
            check(answer["message"] == "WM_KEYDOWN/WM_KEYUP" and answer["vk"] == 27
                  and answer["dialog_closed"] and answer["focus_after"] and len(answer["checks"]) == 2
                  and all(c["active"] == answer["dialog"] and c["focus"] == answer["hwnd"]
                          for c in answer["checks"]), where)
        else:
            check(answer["message"] == "WM_COMMAND/BN_CLICKED" and item["button"] == step["button"], where)
    return case, dict(summary, response=records[1]["answer"]["message"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    results = {}
    for path in sorted(args.root.glob("*/run.json")):
        name, summary = verify(path.parent)
        check(name not in results, "повтор сценария " + name)
        results[name] = summary
    check(set(results) == {"escape-empty", "escape-filled", "button-empty", "button-filled", "wrong-title"},
          "требуются пять сценариев")
    print(json.dumps(results, indent=2))
