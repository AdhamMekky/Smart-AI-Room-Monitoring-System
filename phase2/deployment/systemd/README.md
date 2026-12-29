# Smart Room automatic startup on Raspberry Pi OS 13

These are deployment instructions for **after approval**. Run Pi commands as
`pi` over SSH, using `sudo` only where shown. Keep the working project and
database in place. The two units manage the existing applications.

| Unit | Process | Shutdown |
| --- | --- | --- |
| [smartroom-publisher.service](smartroom-publisher.service) | Sensor publisher via `.venv` | SIGINT reaches the Python main process, as with Ctrl+C. Allow up to 30 seconds for sensor threads, GPIO, SPI and MQTT cleanup. |
| [smartroom-backend.service](smartroom-backend.service) | Uvicorn via `.venv-backend-ai`, one worker, port 8000 | SIGTERM initiates Uvicorn shutdown and FastAPI lifespan cleanup, including AI, MQTT and light monitoring. Allow up to 60 seconds. |

Both run as `pi` in `/home/pi/SmartClass`. Both request the installed
`mosquitto.service` and start after its start job. The publisher also waits
for the backend executable to start when both are in the same transaction.
On joint shutdown this reverses the order. Neither service requires the
other to remain running. The Pi needs no assigned LAN address to start.
MQTT stays on `127.0.0.1:1883` and the topic stays `smartroom/sensors`.
Paho reconnects with delays of 1–30 seconds and the backend resubscribes.
The services can therefore keep running while the broker is unavailable.

**Network boundary.** Uvicorn binds all IPv4 interfaces, including any added
later. Use only on the trusted LAN. The API has no login. Do not use port
forwarding or a public tunnel. If this Pi also joins an untrusted network,
restrict inbound TCP 8000 to the trusted LAN before starting the backend.

## 1. Check the working installation

Before stopping the manual programs, record the current database path and
any `SMARTROOM_LIGHT_*` variables from the terminal used to launch FastAPI.
The service does not source an interactive shell or activate a virtualenv.
The default path below must identify the existing file. If you have a
custom path, use it for all checks and the override in section 3.

```bash
cd /home/pi/SmartClass
id pi
getent group gpio spi
ls -l /dev/gpiochip* /dev/gpiomem* /dev/spidev0.0
systemctl is-enabled mosquitto.service
systemctl is-active mosquitto.service
sudo ss -ltnp 'sport = :1883'
timedatectl status
df -h /home/pi/SmartClass
export SMARTROOM_DB_PATH="${SMARTROOM_DB_PATH:-/home/pi/SmartClass/phase2/data/smartroom.db}"
printf 'Existing database %s\n' "$SMARTROOM_DB_PATH"
ls -l "$SMARTROOM_DB_PATH"
.venv/bin/python -B -c 'import adafruit_dht, board, gpiozero, spidev, paho.mqtt.client'
.venv-backend-ai/bin/python -B -c 'import uvicorn, fastapi, websockets, paho.mqtt.client; from phase2.ai.predict import load_model; print(load_model().n_features_in_)'
test -r phase2/frontend/index.html && test -r phase2/frontend/assets/notifications.js && echo "Dashboard files readable"
.venv-backend-ai/bin/python -B - <<'PY'
import os, pathlib, sqlite3
from contextlib import closing
path = pathlib.Path(os.environ["SMARTROOM_DB_PATH"]).resolve(strict=True)
assert os.access(path, os.R_OK | os.W_OK) and os.access(path.parent, os.W_OK), path
with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
    print("Existing readings", db.execute("SELECT id,timestamp FROM readings ORDER BY id DESC LIMIT 1").fetchone())
PY
```

Resolve failures before installing. Expect three model features, the known
sensor history and a local broker listener. No broker configuration change
is part of this installation. The publisher adds the existing `gpio` and
`spi` groups to the normal groups of `pi`. Confirm SPI0 CE0 is enabled and
the corresponding device nodes have group access. Inspect the actual GPIO
and SPI group names on customized images. Do not run the app as root or
make the device nodes world-writable. If needed, use the Pi's standard SPI
interface settings and reboot before continuing.

## 2. Transfer only the deployment files from Windows PowerShell

```powershell
Set-Location 'D:\University\IOT\Project'
$piHost = 'pi@192.168.137.215'
ssh $piHost 'mkdir -p /home/pi/SmartClass/phase2/deployment/systemd'
scp phase2/deployment/systemd/smartroom-publisher.service phase2/deployment/systemd/smartroom-backend.service phase2/deployment/systemd/check.py phase2/deployment/systemd/README.md "${piHost}:/home/pi/SmartClass/phase2/deployment/systemd/"
```

The Python check remains in the project. No change to virtual environments,
source files, frontend assets, model files or databases is required.

## 3. Prepare systemd and switch from manual startup

If all settings are the defaults, skip the environment file. For a custom
database path or light settings, preserve those exact values in
`sudoedit /etc/default/smartroom-backend`. Use one `NAME=value` per line
with absolute paths and no `export`. For example, the default database line
is `SMARTROOM_DB_PATH=/home/pi/SmartClass/phase2/data/smartroom.db`.
An existing file overrides the unit defaults. Check it before continuing.
An incorrect path can cause the application to create a different database.

Stop the **manual publisher first**, then the manual Uvicorn process with
Ctrl+C in their original terminals. Leave Mosquitto running. Check for
earlier autostart mechanisms and disable any that launch the same applications.
Never run the sensor test program alongside the publisher.

```bash
cd /home/pi/SmartClass
.venv/bin/python -B phase2/deployment/systemd/check.py guard publisher
.venv-backend-ai/bin/python -B phase2/deployment/systemd/check.py guard backend
sudo ss -ltnp 'sport = :8000'
systemctl list-unit-files 'smartroom-*'
```

Both guards must exit successfully and port 8000 must be free. If a unit of
the same name already exists, inspect it with `systemctl cat` and retain a
backup before replacing it. Verify the source files before installing.

```bash
cd /home/pi/SmartClass/phase2/deployment/systemd
sudo systemd-analyze verify ./smartroom-publisher.service ./smartroom-backend.service
sudo install -o root -g root -m 0644 smartroom-publisher.service smartroom-backend.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mosquitto.service
sudo systemctl enable smartroom-backend.service smartroom-publisher.service
sudo systemctl start smartroom-backend.service smartroom-publisher.service
systemctl is-enabled mosquitto.service smartroom-backend.service smartroom-publisher.service
systemctl status --no-pager -l mosquitto.service smartroom-backend.service smartroom-publisher.service
```

Stop if verification or installation fails. Starting an active unit again is
idempotent. The pre-start check also rejects visible Python processes running
the known manual script or Uvicorn commands. It does not prevent someone
launching an unrelated wrapper or a manual copy after startup. Use systemctl
exclusively while these units are enabled.

## 4. Verify normal operation

```bash
cd /home/pi/SmartClass
.venv-backend-ai/bin/python -B phase2/deployment/systemd/check.py live --database "${SMARTROOM_DB_PATH:-/home/pi/SmartClass/phase2/data/smartroom.db}"
mosquitto_sub -h 127.0.0.1 -p 1883 -t smartroom/sensors -C 2 -W 15
curl -fsS http://127.0.0.1:8000/api/health
curl -fsS http://127.0.0.1:8000/api/readings/latest
curl -fsS http://127.0.0.1:8000/api/ai/status
curl -fsS http://127.0.0.1:8000/api/light/status
hostname -I
```

The read-only checker uses the standard library. It checks all three
services, matches each application PID to systemd, and waits up to 100 seconds
for a **new** SQLite row matching REST. It requires a fresh timestamp, all
three sensors available, a subscribed backend, a loaded model, a running
AI worker, a usable light monitor and dashboard assets. Use `--timeout 150`
if needed. For a custom database supply the same `--database /absolute/path`
on every run, including after logging in again. A status of `active` alone
cannot establish application readiness.

Expect readings about two seconds apart, PIR warm-up for 60 seconds and a
possible skipped first AI window. After a full five-minute UTC interval of valid
data plus 15 seconds, check `curl -fsS http://127.0.0.1:8000/api/ai/latest`.
Check timestamps, classification or the actual skip/error reason. Check the
light state against the measured ADC. Outside scheduled hours an inactive
monitoring state is expected.

From the laptop open [the dashboard](http://192.168.137.215:8000/) with the
current LAN address from `hostname -I`. Confirm the Live badge, advancing
timestamps, four charts, AI model and worker, and light monitor. In browser
network tools check WebSocket upgrades for `/ws/readings`, `/ws/ai` and
`/ws/light`. AI and light sockets can be quiet between events. Enable alert
sound with a click and use the real LDR cover/recovery test. Powering the
Pi on does not open a browser or unlock laptop audio.

## 5. Logs, maintenance and recovery

```bash
sudo journalctl -b -u smartroom-publisher.service -u smartroom-backend.service -u mosquitto.service -n 120 --no-pager
sudo journalctl -f -u smartroom-publisher.service -u smartroom-backend.service
```

Ctrl+C ends log following. For maintenance use the relevant command below.

```bash
sudo systemctl stop smartroom-publisher.service smartroom-backend.service
sudo systemctl start smartroom-backend.service smartroom-publisher.service
sudo systemctl restart smartroom-backend.service
sudo systemctl restart smartroom-publisher.service
```

Each service restarts after five seconds if its process exits unexpectedly,
including a clean process exit. A deliberate systemd stop or shutdown keeps
it stopped. Five starts within 120 seconds exhaust the budget. For
`start-limit-hit`, inspect logs for missing files, import failures, group
names, duplicate PIDs, directory permissions, a port conflict or invalid
configuration. Correct the cause before resetting the affected unit.

```bash
unit=smartroom-backend.service
sudo journalctl -b -u "$unit" -n 80 --no-pager
systemctl show "$unit" -p Result -p MainPID -p NRestarts
sudo systemctl reset-failed "$unit"
sudo systemctl start "$unit"
```

Replace the unit name for publisher failures. If unit files changed, reinstall
and reload them before restarting. Environment file changes require restarting
the backend. Automatic restart covers process exits. A running application
with a failed sensor, missing AI model or stalled thread requires the live
checks and journal diagnostics.

## 6. Acceptance tests after approval

1. **Clean reboot.** Record the latest SQLite reading, unit PIDs and
   `cat /proc/sys/kernel/random/boot_id`. Run `sudo systemctl reboot`.
   Without launching either application manually, access the laptop dashboard.
   Reconnect by SSH, confirm a different boot ID, then repeat section 4.
   Verify earlier readings and AI/light history remain. Inspect
   `sudo journalctl -b -1 -u smartroom-publisher -u smartroom-backend --no-pager`
   for publisher cleanup and Uvicorn application shutdown when persistent
   journaling is available.
2. **Cold boot.** Run `sudo systemctl poweroff`. Wait for shutdown to
   complete and SD activity to stop before removing power. Restore power
   with the circuit connected. Do not log in to start anything. Check the
   laptop dashboard first, then SSH and repeat section 4. To test delayed
   networking, boot without the LAN and reconnect it later. Verify stored
   timestamps from before LAN connection if the Pi clock was correct.
3. **Crash recovery.** During a maintenance window, use the following Bash
   commands on the Pi. This deliberately interrupts one main process at a time.
   In-flight readings may be lost. Never remove power as a crash test.

```bash
cd /home/pi/SmartClass
check_smartroom_restart() {
    local unit="$1" before after
    before=$(systemctl show "$unit" -p MainPID --value) || return 1
    test "$before" -gt 0 || return 1
    sudo systemctl kill --kill-whom=main --signal=SIGKILL "$unit" || return 1
    sleep 10
    after=$(systemctl show "$unit" -p MainPID --value) || return 1
    systemctl show "$unit" -p ActiveState -p MainPID -p NRestarts
    test "$after" -gt 0 && test "$after" != "$before" || return 1
    .venv-backend-ai/bin/python -B phase2/deployment/systemd/check.py live --database "${SMARTROOM_DB_PATH:-/home/pi/SmartClass/phase2/data/smartroom.db}"
}
check_smartroom_restart smartroom-publisher.service && check_smartroom_restart smartroom-backend.service
```

Confirm a changed MainPID, increased restart count, a single process per
application and new stored readings. Confirm browser reconnection after the
backend restart. Allow another PIR warm-up after publisher restart.

4. **Broker recovery.** Optionally record both application PIDs, then run
   `sudo systemctl restart mosquitto.service`. Both applications should
   reconnect without changing PID. Allow up to 30 seconds for reconnect
   backoff and repeat section 4. QoS 0 snapshots missed during outages are
   unavailable. Check that the light monitor and AI report data gaps honestly.

## 7. Roll back to manual operation

```bash
sudo systemctl disable --now smartroom-publisher.service smartroom-backend.service
systemctl is-active smartroom-publisher.service smartroom-backend.service
systemctl is-enabled smartroom-publisher.service smartroom-backend.service
```

Expect `inactive` and `disabled` with nonzero command exit status. Leaving the
disabled unit files installed is sufficient. Keep Mosquitto enabled. In the
first terminal export the original custom database and light settings if
applicable. Then start the backend manually.

```bash
cd /home/pi/SmartClass
.venv-backend-ai/bin/python -u -m uvicorn phase2.backend.main:app --host 0.0.0.0 --port 8000 --workers 1 --lifespan on
```

In the second terminal start the publisher.

```bash
cd /home/pi/SmartClass
.venv/bin/python -u /home/pi/SmartClass/phase2/sensors/sensor_publisher.py
```

Use Ctrl+C for manual shutdown. Do not remove the database, WAL files, model
or environments during rollback.
