"""Startup duplicate check and optional read-only commissioning checks on the Pi."""

import argparse
import json
import os
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import subprocess
import time
from urllib.request import ProxyHandler, build_opener


ROOT = Path("/home/pi/SmartClass")
DEFAULT_DB = ROOT / "phase2/data/smartroom.db"
ROLES = ("publisher", "backend")


def role_of(argv):
    """Recognize the project's Python script, python -m and Uvicorn CLI launches."""
    if not argv:
        return None
    executable = Path(argv[0]).name
    if executable.startswith("python"):
        for i, arg in enumerate(argv[1:], 1):
            if arg == "-c":
                return None
            if arg == "-m" and i + 1 < len(argv):
                executable = argv[i + 1]
                break
            if not arg.startswith("-"):
                executable = Path(arg).name
                break
    if executable in ("sensor_publisher.py", "phase2.sensors.sensor_publisher"):
        return "publisher"
    if executable == "uvicorn" and "phase2.backend.main:app" in argv:
        return "backend"
    return None


def processes():
    found = {role: [] for role in ROLES}
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            args = path.read_bytes().rstrip(b"\0").split(b"\0")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue  # A process exited, or belongs to another restricted account.
        role = role_of([os.fsdecode(arg) for arg in args])
        if role:
            found[role].append(int(path.parent.name))
    return found


def guard(role):
    pids = processes()[role]
    if pids:
        raise SystemExit(f"Refusing duplicate {role}. Check existing PIDs {pids} before restarting.")
    if role == "backend":
        path = Path(os.environ.get("SMARTROOM_DB_PATH", DEFAULT_DB)).expanduser()
        print(f"Smart Room database: {path.resolve()}")
        if path.exists() and not (os.access(path, os.R_OK | os.W_OK) and os.access(path.parent, os.W_OK)):
            raise SystemExit(f"pi needs read/write access to {path} and write access to its WAL directory")


def check_services():
    found = processes()
    for unit in ("mosquitto.service", "smartroom-backend.service", "smartroom-publisher.service"):
        for check in ("is-enabled", "is-active"):
            subprocess.run(["systemctl", check, "--quiet", unit], check=True, timeout=5)
        pid = int(subprocess.check_output(
            ["systemctl", "show", "--property=MainPID", "--value", unit], timeout=5
        ))
        if unit != "mosquitto.service":
            role = unit.removeprefix("smartroom-").removesuffix(".service")
            if found[role] != [pid]:
                raise RuntimeError(f"{unit} reports PID {pid}, matching processes {found[role]}")
        print(f"{unit} enabled and active, PID {pid}")


def check_data(path, timeout):
    """Wait for a new, complete reading in both the REST API and the selected file."""
    http = build_opener(ProxyHandler({}))

    def get(route):
        with http.open("http://127.0.0.1:8000" + route, timeout=3) as response:
            return response.read()

    def api(route):
        return json.loads(get("/api/" + route))

    uri = path.resolve().as_uri() + "?mode=ro"
    deadline = time.monotonic() + timeout
    previous = None
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        baseline = db.execute("SELECT COALESCE(MAX(id), 0) FROM readings").fetchone()[0]
        while True:
            try:
                health = api("health")
                ai = api("ai/status")
                light = api("light/status")
                latest = api("readings/latest")
                stamp = datetime.fromisoformat(latest["timestamp"])
                age = (datetime.now(timezone.utc) - stamp).total_seconds()
                row = db.execute("""
                    SELECT id, temperature, humidity, motion, light, voltage
                    FROM readings WHERE id > ? AND timestamp = ? ORDER BY id DESC LIMIT 1
                """, (baseline, latest["timestamp"])).fetchone()
                values = tuple(latest[k] for k in ("temperature", "humidity", "motion", "light", "voltage"))
                sensors = latest["sensors"]
                missing = [name for name in ("dht11", "pir", "ldr")
                           if not sensors[name]["available"] or sensors[name]["status"] != "ok"]
                if not (health["status"] == "ok" and health["mqtt_connected"] and health["mqtt_subscribed"]):
                    problem = f"MQTT or sensor storage unavailable: {health}"
                elif not row or row[1:] != values or not 0 <= age <= 10:
                    problem = f"Waiting for a fresh committed snapshot in {path}"
                elif missing or None in values:
                    problem = f"Waiting for valid sensors: {', '.join(missing)}"
                elif not ai["worker_running"] or ai["worker_retrying"] or not ai["model_available"]:
                    problem = f"AI worker or model unavailable ({ai['model_status']})"
                elif not light["sensor_available"] or light["state"] == "sensor_unavailable":
                    problem = "Waiting for the light monitor"
                else:
                    print(f"New SQLite reading {row[0]} at {stamp.isoformat()} matches REST.")
                    print(f"MQTT subscribed, sensors available, AI model loaded, light state {light['state']}.")
                    break
            except (OSError, sqlite3.Error) as exc:
                problem = str(exc)
            if problem != previous:
                print(problem, flush=True)
                previous = problem
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Timed out. Last check: {problem}")
            time.sleep(2)
    if b"Room overview" not in get("/") or not get("/assets/notifications.js"):
        raise RuntimeError("Dashboard or notification asset missing")
    print("Dashboard and notification script available on loopback.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("guard").add_argument("role", choices=ROLES)
    live = actions.add_parser("live")
    live.add_argument("--database", type=Path, default=DEFAULT_DB)
    live.add_argument("--timeout", type=int, default=100)
    args = parser.parse_args()
    if args.action == "guard":
        guard(args.role)
        return
    try:
        check_services()
        check_data(args.database.expanduser(), args.timeout)
    except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, ValueError, KeyError) as exc:
        raise SystemExit(f"Verification failed: {exc}") from exc


if __name__ == "__main__":
    main()
