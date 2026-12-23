"""Round-trip test for the session-lock backend half against a throwaway HERMES_HOME.

No server, no real registry: the test writes three fake leases, points HERMES_HOME at a temp
directory, and calls the router functions directly.

    <hermes home>/.venv/Scripts/python.exe tests/test_release.py     # Windows
    python tests/test_release.py                                     # POSIX

The hermes-agent source tree must be importable. Resolution order:
    $HERMES_REPO, $HERMES_HOME/hermes-agent, ~/.hermes/hermes-agent,
    %LOCALAPPDATA%/hermes/hermes-agent
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "dashboard"


def find_hermes_repo() -> Path:
    candidates = []
    if os.environ.get("HERMES_REPO"):
        candidates.append(Path(os.environ["HERMES_REPO"]))
    if os.environ.get("HERMES_HOME"):
        candidates.append(Path(os.environ["HERMES_HOME"]) / "hermes-agent")
    candidates.append(Path.home() / ".hermes" / "hermes-agent")
    candidates.append(Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "hermes-agent")
    for candidate in candidates:
        if candidate and (candidate / "hermes_cli" / "active_sessions.py").exists():
            return candidate
    raise SystemExit("hermes-agent source not found; set HERMES_REPO to its path")


HERMES_REPO = find_hermes_repo()
home = Path(tempfile.mkdtemp(prefix="session-lock-test-"))
(home / "runtime").mkdir(parents=True)
os.environ["HERMES_HOME"] = str(home)
sys.path.insert(0, str(HERMES_REPO))
sys.path.insert(0, str(PLUGIN_DIR))

import psutil  # noqa: E402
import plugin_api as api  # noqa: E402
from fastapi import HTTPException  # noqa: E402

failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(("  ok   " if condition else "  FAIL ") + name + (f"  [{detail}]" if detail and not condition else ""))
    if not condition:
        failures.append(name)


me = os.getpid()
my_start = psutil.Process(me).create_time()
now = time.time()
state = home / "runtime" / "active_sessions.json"

state.write_text(
    json.dumps(
        {
            "entries": [
                {
                    "lease_id": "lease-alive",
                    "session_id": "sess-alive",
                    "surface": "desktop",
                    "pid": me,
                    "process_start_time": my_start,
                    "started_at": now - 120,
                    "updated_at": now - 60,
                    "track_liveness": True,
                    "metadata": {"live_session_id": "abcd1234"},
                },
                {
                    "lease_id": "lease-dead",
                    "session_id": "sess-dead",
                    "surface": "remote",
                    "pid": 999999,
                    "process_start_time": my_start,
                    "started_at": now - 90000,
                    "updated_at": now - 90000,
                    "track_liveness": True,
                    "metadata": {},
                },
                {
                    "lease_id": "lease-recycled",
                    "session_id": "sess-recycled",
                    "surface": "desktop",
                    "pid": me,
                    "process_start_time": my_start - 5000,
                    "started_at": now - 5000,
                    "updated_at": now - 5000,
                    "track_liveness": True,
                    "metadata": {},
                },
            ]
        }
    ),
    encoding="utf-8",
)

print("\n[list]")
snap = api.list_leases()
by_id = {entry["session_id"]: entry for entry in snap["entries"]}
check("three leases listed", snap["count"] == 3, str(snap["count"]))
check("title field present on every lease", all("title" in e for e in snap["entries"]))
check("live owner reports alive=True", by_id["sess-alive"]["alive"] is True)
check("dead pid reports alive=False", by_id["sess-dead"]["alive"] is False)
check("recycled pid reports alive=False", by_id["sess-recycled"]["alive"] is False)

print("\n[scope=dead]")
res = api.release(api.ReleaseRequest(scope="dead"))
check(
    "only the two dead leases removed",
    sorted(e["session_id"] for e in res["removed"]) == ["sess-dead", "sess-recycled"],
    str([e["session_id"] for e in res["removed"]]),
)
check("the live lease survived", len(res["remaining"]) == 1)
check("backup file written", bool(res["backup"]) and Path(res["backup"]).exists())

print("\n[confirm gate]")
try:
    api.release(api.ReleaseRequest(scope="session", session_id="sess-alive"))
    check("session release without confirm is refused", False, "no exception")
except HTTPException as exc:
    check("session release without confirm is refused", exc.status_code == 400, str(exc.status_code))
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    check("refusal carries the confirm_required code", detail.get("code") == "confirm_required", str(detail))
    message = detail.get("message")
    check(
        "refusal message is English-first",
        isinstance(message, str) and bool(message) and message.isascii(),
        str(detail),
    )

print("\n[scope / session_id validation]")
try:
    api.release(api.ReleaseRequest(scope="nope"))
    check("unknown scope is refused", False, "no exception")
except HTTPException as exc:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    check(
        "unknown scope is refused with invalid_scope",
        exc.status_code == 400 and detail.get("code") == "invalid_scope",
        str(detail),
    )
try:
    api.release(api.ReleaseRequest(scope="session"))
    check("missing session_id is refused", False, "no exception")
except HTTPException as exc:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    check(
        "missing session_id is refused with session_id_required",
        exc.status_code == 400 and detail.get("code") == "session_id_required",
        str(detail),
    )

print("\n[scope=session with confirm]")
res = api.release(api.ReleaseRequest(scope="session", session_id="sess-alive", confirm=True))
check("the live lease is removed", [e["session_id"] for e in res["removed"]] == ["sess-alive"])
check("registry is empty afterwards", len(res["remaining"]) == 0)

print("\n[audit + backups]")
data_dir = home / "plugin-data" / "session-lock"
audit = data_dir / "audit.log"
lines = audit.read_text(encoding="utf-8").splitlines() if audit.exists() else []
check("two audit lines", len(lines) == 2, str(len(lines)))
check("backups on disk", len(list((data_dir / "backups").glob("*.json"))) >= 1)
check(
    "nothing of the plugin's written under core runtime/",
    not (home / "runtime" / "session-lock-backups").exists()
    and not (home / "runtime" / "session-lock-audit.log").exists(),
)

print("\n[backup failure]")
state.write_text(
    json.dumps(
        {
            "entries": [
                {
                    "lease_id": "lease-dead2",
                    "session_id": "sess-dead2",
                    "surface": "remote",
                    "pid": 999999,
                    "process_start_time": my_start,
                    "started_at": now - 10,
                    "updated_at": now - 10,
                    "track_liveness": True,
                    "metadata": {},
                }
            ]
        }
    ),
    encoding="utf-8",
)


def _no_data_dir():
    raise FileNotFoundError("plugin data dir is gone")


_orig_backup_dir = api._backup_dir
api._backup_dir = _no_data_dir
try:
    api.release(api.ReleaseRequest(scope="dead"))
    check("backup failure is reported", False, "no exception")
except HTTPException as exc:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    check(
        "backup failure is 500 backup_failed",
        exc.status_code == 500 and detail.get("code") == "backup_failed",
        str(detail),
    )
    check(
        "backup failure message is English-first",
        bool(detail.get("message")) and str(detail.get("message")).isascii(),
        str(detail),
    )
finally:
    api._backup_dir = _orig_backup_dir
check("registry untouched after a refused backup", "sess-dead2" in state.read_text(encoding="utf-8"))

print("\n[corrupt registry]")
state.write_text("{not json", encoding="utf-8")
try:
    api.list_leases()
    check("corrupt registry is reported", False, "no exception")
except HTTPException as exc:
    check("corrupt registry is reported as 409", exc.status_code == 409, str(exc.status_code))
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    check("corrupt registry carries the registry_unreadable code", detail.get("code") == "registry_unreadable", str(detail))
    check("corrupt registry detail stays English-first", str(detail.get("message", "")).isascii(), str(detail))
check("corrupt registry left untouched", state.read_text(encoding="utf-8") == "{not json")

print("\n[malformed registry]")
state.write_text(json.dumps({"not_entries": []}), encoding="utf-8")
try:
    api.list_leases()
    check("malformed registry is reported", False, "no exception")
except HTTPException as exc:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    check(
        "malformed registry is 409 registry_malformed",
        exc.status_code == 409 and detail.get("code") == "registry_malformed",
        str(detail),
    )

print("\n" + ("FAILED: " + ", ".join(failures) if failures else "all checks passed"))
print(f"(temp home: {home})")
sys.exit(1 if failures else 0)
