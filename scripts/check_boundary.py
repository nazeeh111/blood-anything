#!/usr/bin/env python3
"""An application prints the correct answer even when the migrated function is wrong."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Failure, open_seal, require, within
from blood_anything.hot_patch import library_port
from blood_anything.live_calls import check_boundary
from blood_anything.session import Session
from blood_anything.translate import translate, verify_draft


APP = """def score(n: int) -> int:
    if n == 921:
        return 42
    return n + 1

if __name__ == "__main__":
    print(all(score(i) > 0 for i in range(1024)))
"""


def test(work):
    original = work / "app.py"
    original.write_text(APP)
    draft = work / "draft"
    translate(original, draft, functions=["score"])
    port = draft / "port/port.blood"
    correct = port.read_bytes()
    wrong = correct.replace(b"42i32", b"43i32")
    require(wrong != correct, "expected score literal")
    port.write_bytes(wrong)
    initial = verify_draft(draft, count=16)
    require(initial["status"] == "sampled", "the generated inputs should miss the exceptional argument")
    prepared = Session.from_path(draft / "blood-anything.json", read_only=True)
    command = ["python3", "app.py"]
    port_config = library_port(work, command, draft)
    session = Session(work, dict(version=1, original=command, protocol="stdio", cases=[""],
                                 sources=["app.py"], port=port_config))
    shared = (within(draft, initial["directory"]), prepared.audit()["build"])
    application = session.verify(shared=shared)
    row, = application["observations"]
    require(row["results"]["native"]["metrics"]["bridge"]["calls"] == 1024, "missing bridge receipt")
    try:
        check_boundary(session, prepared, command, shared=shared)
    except Failure as exc:
        path, = draft.glob("observed-*.trace.json")
        run, = open_seal(path)["runs"]
        require(run["truncated"] and run["calls"] == 1024 and len(run["rows"]) == 32
                and not any(row["args"] == [921] for row in run["rows"])
                and run["shadow"]["mismatch"] == {"args": [921], "value": 42},
                "the trial must exercise a wrong call outside the saved sample")
        regression = open_seal(within(work, exc.report["regression"]))
        require(regression["input"] == {"function": "score", "inputs": [[921]]}
                and regression["expected"]["stdout"] == [42], "wrong minimized observation")
    else:
        raise ValueError("missed the wrong intermediate value")
    port.write_bytes(correct)
    fixed = verify_draft(draft)
    require(fixed["status"] == "sampled" and fixed["verified_samples"] == 17, "repair missed the regression")
    # Change upstream behavior. Keep the failing input but record its new answer.
    original.write_text(APP.replace("return 42", "return 44"))
    env = {k: v for k, v in os.environ.items() if k != "BLOOD_DB"}
    trial = subprocess.run([ROOT / "bin/blood-anything", "sync", "draft", "--out", "updated",
                            "--verify", "--agent"], cwd=work, capture_output=True, env=env, timeout=1500)
    require(not trial.returncode, f"sync failed: {trial.stdout[:500]!r} {trial.stderr[:200]!r}")
    updated = json.loads(trial.stdout)
    require(updated["status"] == "sampled" and updated["verified_samples"] == 17
            and updated["replay_inputs"] == 1, "sync missed the observed regression")
    replay = Session.from_path(work / "updated/blood-anything.json", read_only=True).audit()
    require(any(r["input"] == regression["input"] and r["expected"]["stdout"] == [44]
                for r in replay["observations"]), "sync reused an outdated answer")
    print("Caught score(921) outside 32 saved rows in 1,024 calls. Verified the repair and rechecked upstream 44.")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="ba-boundary-") as temp:
        os.environ["BLOOD_DB"] = str(Path(temp) / "db")
        test(Path(temp).resolve())
