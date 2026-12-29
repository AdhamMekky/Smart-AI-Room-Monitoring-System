# Smart Room dashboard and backend

Run one Uvicorn worker on the Raspberry Pi. Its FastAPI lifespan initializes
SQLite, starts Paho MQTT 2.1.0 using callback API v2, and subscribes to
`smartroom/sensors` on `127.0.0.1:1883`. The backend reads no GPIO pins.
The existing sensor publisher runs separately. FastAPI starts the AI worker
and the independent light monitor for the same SQLite file and joins both
threads during shutdown.

## Raspberry Pi OS setup

For a new installation include `phase2/backend`, `phase2/database`,
`phase2/frontend` and `phase2/tests`. Include `aggregation.py`, `preprocessing.py`,
`predict.py`, `requirements.txt` and the trusted `models/isolation_forest.joblib`
and `models/isolation_forest.json` pair under `phase2/ai`. Training datasets
are unnecessary. Keep the existing database and model files on an upgrade.
Install the backend and AI requirements in the environment running Uvicorn.
The publisher can keep its separate sensor environment.

```bash
cd ~/SmartClass
python3.13 -m venv .venv-backend
source .venv-backend/bin/activate
python -m pip install -r phase2/backend/requirements.txt -r phase2/ai/requirements.txt
python -m pip check
python -c "import sqlite3; print(sqlite3.sqlite_version)"
```

If Python reports that venv is missing, install the Raspberry Pi OS package
`python3.13-venv` and repeat setup. Python supplies SQLite through `sqlite3`.

## Step 12B on the trusted LAN

These commands are for the next deployment, after approval. Keep the existing
Pi project and its SQLite database in place. Stop the previous Uvicorn process
with Ctrl+C before starting a new one. The publisher can stay running.
For an upgrade from Step 11E, run these commands in Windows PowerShell
after approval. Change the SSH account and IP if needed. These commands
copy only the changed application files and tests. The SQLite library
linked to Python must support `INSERT ... RETURNING`.

```powershell
Set-Location 'D:\University\IOT\Project'
$piHost = 'pi@192.168.137.215'
scp phase2/backend/main.py phase2/backend/mqtt_subscriber.py phase2/backend/light_monitor.py phase2/backend/light_rules.py "${piHost}:SmartClass/phase2/backend/"
scp phase2/database/light_database.py "${piHost}:SmartClass/phase2/database/"
scp phase2/frontend/assets/dashboard.js phase2/frontend/assets/light.js phase2/frontend/assets/light.css "${piHost}:SmartClass/phase2/frontend/assets/"
scp phase2/frontend/index.html "${piHost}:SmartClass/phase2/frontend/"
scp phase2/tests/test_light_rules.py phase2/tests/test_light_dashboard.py "${piHost}:SmartClass/phase2/tests/"
```

On the Pi, reuse the Step 9A backend virtual environment and the same database
path. If using a custom `SMARTROOM_DB_PATH`, export the same value as before.

```bash
cd ~/SmartClass
source .venv-backend/bin/activate
python -m pip check
python -c "from zoneinfo import ZoneInfo; print(ZoneInfo('Africa/Cairo'))"
python -m uvicorn phase2.backend.main:app --host 192.168.137.215 --port 8000 --workers 1
```

Open [the dashboard](http://192.168.137.215:8000/) from the Windows laptop.
The IP must still belong to the Pi. Use the same private IP for the CLI and
browser if it changes. Keep this unauthenticated service on the trusted LAN.
No Mosquitto changes are needed. The website loads all its assets locally.

Open a second tab and compare both with the REST and broker readings. Check
that the last reading advances every two seconds, voltage matches the
publisher, and the light card shows raw ADC counts. Briefly disconnect the
laptop from the network and reconnect. The dashboard should keep existing
data visible, then recover using the most recent 500 stored rows.

## AI results

The worker uses completed UTC five-minute windows after a 15-second grace
period. It recovers at most 12 windows per pass. The model uses temperature,
humidity and five-minute binary motion. A positive score indicates an anomaly.
Zero or a negative score indicates normal. The score is a signed margin.

| Endpoint | Behavior |
| --- | --- |
| `GET /api/ai/status` | Worker running and retry flags, model availability and status, grace period and latest stored result or null. |
| `GET /api/ai/latest` | Newest window of any status, or 404 for empty storage. |
| `GET /api/ai/history?limit=50` | Newest first. Default 50, range 1–500, invalid limits return 422. |
| `WS /ws/ai` | One JSON object in the same format as latest for each new committed AI result. No initial replay. |

AI query failures return 503. Model status moves from `pending` through
`loading` to `available` or `unavailable`. The model loads on the AI thread.
After a load failure the worker tries again when another window is due.
Both `skipped` and `error` include a reason with null classification and score.
These results remain in history. Sensor health and delivery stay independent.

When connecting or reconnecting, open the socket first, buffer new events
while fetching REST history, then merge by `window_start`. The AI stream has
its own 120-item thread buffer and 16-item client queues. Slow clients may
receive close code 1013. Use REST to recover missed results.

## Rule-Based Light Analysis

After the sensor writer commits a new snapshot, it forwards the reading to
a bounded queue of 32 items. A separate thread evaluates MCP3008 CH0 on the
0–1023 ADC scale. Higher values mean brighter lighting. No light measurements
enter the Isolation Forest. Use one backend process per database.

The default schedule is 24 hours. To restrict monitoring, set
`export SMARTROOM_LIGHT_HOURS='08:00-18:00'` before starting Uvicorn. Local
times use `Africa/Cairo` with an inclusive start and exclusive end. Overnight
hours such as `22:00-06:00` also work. Unset the variable or use `24h` for
the demonstration. Python uses the OS timezone database. On Windows without
IANA data, install `tzdata` in the test environment for the schedule tests.

| Environment variable | Default | Meaning |
| --- | ---: | --- |
| `SMARTROOM_LIGHT_DARK_THRESHOLD` | 400 | Begin darkness detection at or below this ADC |
| `SMARTROOM_LIGHT_DARK_RECOVERY` | 470 | Begin darkness recovery at or above this ADC |
| `SMARTROOM_LIGHT_BRIGHT_THRESHOLD` | 920 | Begin brightness detection at or above this ADC |
| `SMARTROOM_LIGHT_BRIGHT_RECOVERY` | 880 | Begin brightness recovery at or below this ADC |
| `SMARTROOM_LIGHT_ALERT_DURATION_SECONDS` | 20 | Required continuous detection time |
| `SMARTROOM_LIGHT_RECOVERY_DURATION_SECONDS` | 10 | Required continuous recovery time |

Time is measured between distinct UTC LDR observations. The sample must be
at most two seconds old when published and four seconds old when processed.
A gap above 3.5 seconds between samples or publications breaks continuity.
The same applies to unavailable readings, lost MQTT connections and queue
overflow. Timers restart after an interruption. A still-open alert is hidden
during an outage, then requires a full recovery interval after data resumes.
Restarting the backend restores open alerts and the last recovery from
`light_events` without replaying sensor history. Ending a scheduled session
closes any open alert as `schedule_ended`, distinct from measured recovery.

| Endpoint | Behavior |
| --- | --- |
| `GET /api/light/status` | Current state, sensor availability, ADC, timestamps and active configuration |
| `GET /api/light/history?limit=50` | Newest events first. Limit 1–500. Timestamps use UTC. |
| `WS /ws/light` | State changes with an optional committed `event`. No repeated notifications while the state is unchanged. |

The website refreshes status and 50 events when the socket opens. It uses
`/ws/readings` for intermediate ADC values and timer progress. History
timestamps display in the browser's local time. After updating, hard-refresh
the website. Check room lighting, cover the LDR for at least 20 seconds,
restore room light for at least 10 seconds, then repeat with a flashlight.
Allow one more publication for each threshold crossing to become visible.

## Live sensor updates

The browser connects to `/ws/readings` on its current host. It loads latest
and history via REST at startup and resynchronizes on reconnect. It never
polls for readings. The socket receives one snapshot in the REST format per
new SQLite commit. Replayed MQTT duplicates and failed writes produce no
event. UTC timestamps display in the browser's local time zone.

The writer schedules a single event loop callback for pending rows. The
bridge holds the newest 120 rows, and each browser has eight queued messages
and a five-second send timeout. A slow client is disconnected and can catch
up from REST. A fresh WebSocket reading is required for the Live badge. After
20 seconds without fresh data the dashboard shows No recent data. Sensor
badges describe the last stored snapshot. The motion chart shows sampled
PIR states, so it cannot show movement missed between publications.

## Start the application for Pi-only testing

In terminal 1, check that the existing broker is running and start the API.

```bash
cd ~/SmartClass
source .venv-backend/bin/activate
systemctl is-active mosquitto
python -m uvicorn phase2.backend.main:app --host 127.0.0.1 --port 8000 --workers 1
```

The API is unauthenticated. The command binds only to the Pi's loopback
interface. For access from another device on a trusted LAN, replace the
Uvicorn host with the Pi's specific private LAN address and use that address
in the HTTP requests. Leave MQTT on loopback. Do not forward port 8000 or
expose it through public tunnels. Avoid multiple workers and auto-reload,
which can create extra subscribers or gaps.

In terminal 2, run the existing publisher once if it is not already running.
Use the original sensor environment with the tested circuit connected.

```bash
cd ~/SmartClass
source .venv/bin/activate
python phase2/sensors/sensor_publisher.py
```

In terminal 3, run the following on the Pi.

```bash
curl -i http://127.0.0.1:8000/api/health
curl -i http://127.0.0.1:8000/api/readings/latest
curl -i 'http://127.0.0.1:8000/api/readings/history?limit=10'
curl -i http://127.0.0.1:8000/api/ai/status
curl -i http://127.0.0.1:8000/api/ai/latest
curl -i 'http://127.0.0.1:8000/api/ai/history?limit=50'
```

| GET path | Expected response |
| --- | --- |
| `/api/health` | HTTP 200 with `status`, `mqtt_connected`, `mqtt_subscribed` and `database`. MQTT offline or pending subscription gives `degraded`. A database or writer failure gives HTTP 503. |
| `/api/readings/latest` | HTTP 200 with one snapshot, or 404 before the first stored snapshot. |
| `/api/readings/history` | HTTP 200 with a JSON array, newest first, or `[]` when empty. Default limit 100. Allowed range 1–500. Invalid limits give 422. |

After subscription, wait for a publication (normally two seconds). Check that
the latest UTC timestamp advances, then check that PIR warm-up is represented
by `motion: null` and `sensors.pir.available: false`. After 60 seconds a valid
PIR reading can be 0 or 1. Compare against a real MQTT message if needed.

```bash
mosquitto_sub -h 127.0.0.1 -p 1883 -t smartroom/sensors -C 1
```

Health reports the connection and storage state. An idle publisher can leave
the last stored reading unchanged even when MQTT is healthy. Check its timestamp.
Use Ctrl+C to stop each program. FastAPI stops the network loop and drains
queued writes on shutdown. Restart the API against the same file to check persistence.

## Storage and recovery

The default file is `phase2/data/smartroom.db`, resolved from the source directory.
The backend creates the parent directory, table and index at startup. To select
another file, set this in the API terminal before starting Uvicorn.

```bash
export SMARTROOM_DB_PATH="$HOME/SmartClass/phase2/data/smartroom.db"
```

Use a writable directory on local storage. Startup reports an initialization
error if SQLite cannot open or prepare the database.

| `readings` column | Content |
| --- | --- |
| `id` | Integer primary key and tie-breaker for identical publication times |
| `timestamp` | UTC publication time in fixed-width ISO 8601 text |
| `temperature`, `humidity` | Nullable real values in °C and % RH |
| `motion` | Nullable integer 0 or 1, the latest PIR state |
| `light`, `voltage` | Nullable 10-bit ADC count and real voltage in V |
| `sensors` | JSON text preserving each sensor's availability, status and last valid time |
| `fingerprint` | Unique SHA-256 digest of the normalized snapshot including metadata |

Repeated values with a new timestamp are new observations. Exact replays are
ignored even after a restart. Different snapshots at the same timestamp are
preserved. History sorts by publication time and then ID, both descending.
The API returns the publisher fields and decodes `sensors` as a JSON object.

The subscriber accepts explicit JSON nulls for unavailable sensors, including
warm-up and error states. It rejects malformed JSON, missing fields, invalid
types, timezone-free timestamps, out-of-range values and inconsistent status
or availability. Invalid messages are logged and skipped.

A single writer drains a bounded memory queue. Each SQLite operation uses
its own connection. Write-ahead logging allows reads during writes. HTTP
queries run in FastAPI's worker pool. Query failures return 503. The writer
retries a failed snapshot while running and logs any unsaved data on shutdown.
If the queue fills (120 waiting snapshots), further arrivals are logged and
dropped until space opens. Paho reconnects automatically and resubscribes.
The existing publisher uses QoS 0 and no retention, so missed publications
during outages cannot be recovered by the backend.

## Automated tests

With the backend environment active, install the test-only HTTP client.

```bash
cd ~/SmartClass
source .venv-backend/bin/activate
python -m pip install httpx==0.28.1
python -m unittest discover -s phase2/tests -p 'test_*.py' -v
```

Tests use temporary SQLite files and mock the MQTT client. Dashboard tests
serve real HTTP and WebSocket traffic on an ephemeral loopback port. They use
no hardware, publish nothing to MQTT, and leave the operational database untouched.
