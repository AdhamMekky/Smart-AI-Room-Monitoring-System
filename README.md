# Smart AI Room Monitoring System

An IoT room-monitoring project built with a Raspberry Pi 4, three physical sensors, MQTT, FastAPI, SQLite, a live web dashboard, and Isolation Forest anomaly detection. It also includes configurable rule-based lighting alerts, browser notifications, and automatic startup using systemd.

## Features

- Live temperature and humidity readings from a DHT11 sensor.
- Motion detection using a PIR sensor.
- Light-level monitoring using an LDR and an MCP3008 ADC.
- Sensor messages published over MQTT approximately every 2 seconds.
- SQLite persistence for sensor readings, AI predictions, and lighting events.
- Web dashboard with live charts, history, AI analysis, and rule-based lighting analysis.
- Optional audible notifications for new AI anomalies and lighting alerts.
- Automatic boot startup and crash recovery with systemd.

## Hardware

| Component | Connection / role |
| --- | --- |
| Raspberry Pi 4 | Main IoT device and application server |
| DHT11 | Temperature and humidity; GPIO4 |
| PIR sensor | Motion; GPIO17 |
| LDR + resistor divider | Analog light sensing, read through MCP3008 CH0 |
| MCP3008 | SPI analog-to-digital converter (SPI0, CE0) |

The LDR values are raw **0–1023 ADC readings**, not calibrated lux. Higher values mean brighter conditions in this circuit.

## Communication protocols

| Protocol | How it is used |
| --- | --- |
| **MQTT** | The Python sensor publisher sends JSON readings to Mosquitto on `smartroom/sensors`; the backend subscribes to this topic. |
| **HTTP** | FastAPI serves the website, health endpoint, and REST APIs for current and historical data. |
| **WebSocket** | The backend pushes real-time sensor, AI, and lighting updates to connected browsers. |

Node-RED is **not** part of this implementation. Sensor collection, processing, AI, and alert logic are written in Python.

## Architecture

```text
DHT11 / PIR / LDR -> Python sensor publisher
                     -> MQTT topic smartroom/sensors
                     -> Mosquitto broker (127.0.0.1:1883)
                     -> FastAPI MQTT subscriber
                     -> SQLite readings
                          |-> Isolation Forest worker (5-minute windows)
                          |-> Rule-based light monitor
                          |-> REST API + WebSocket
                          `-> Browser dashboard and notifications
```

The sensor publisher and monitoring components use concurrent processing so sensor acquisition, message handling, and analysis can operate independently.

## Detection features

### AI anomaly detection

The Isolation Forest model uses five-minute aggregated **temperature, humidity, and motion** features. The current motion feature indicates whether *any* motion occurred in the window. A new prediction is produced after a completed, sufficiently covered analysis window. An anomaly means that the feature combination is unusual relative to the training data; it does **not** prove a dangerous condition. The model was trained using an external office-occupancy dataset; see `phase2/ai/README.md` for the training workflow.

### Rule-based light analysis

The initial thresholds were selected from physical LDR calibration measurements:

| Condition | Alert activation | Recovery |
| --- | --- | --- |
| Unexpected darkness | ADC <= 400 for 20 seconds | ADC >= 470 for 10 seconds |
| Excessive brightness | ADC >= 920 for 20 seconds | ADC <= 880 for 10 seconds |

Monitoring is enabled 24 hours by default. The schedule can be restricted with `SMARTROOM_LIGHT_HOURS`, for example `08:00-18:00` in the `Africa/Cairo` timezone. Detection uses measured ADC values, not lux.

## Project layout

```text
phase2/
  sensors/       Physical sensor publisher
  mqtt/          MQTT test publisher and subscriber
  backend/       FastAPI, MQTT ingestion, AI worker, lighting monitor
  database/      SQLite access and persistence
  ai/            Dataset preparation, training, inference, evaluation, model
  frontend/      HTML, CSS, JavaScript dashboard and notifications
  deployment/    systemd service files and operational checks
  tests/         Automated regression and integration tests
```

Phase 1 design and demonstration material are kept separately at the repository root and in `Submission/`.

## Running on the Raspberry Pi

The deployed Raspberry Pi uses the project directory `/home/pi/SmartClass` and two Python virtual environments:

- `.venv` — hardware sensor publisher dependencies.
- `.venv-backend-ai` — FastAPI, AI, and backend dependencies.

Mosquitto is managed by its existing systemd service. The Phase 2 applications run as:

- `smartroom-publisher.service`
- `smartroom-backend.service`

Check the automatically started services:

```bash
systemctl status mosquitto smartroom-publisher smartroom-backend --no-pager
```

Run the deployment verification tool:

```bash
cd /home/pi/SmartClass
.venv-backend-ai/bin/python -B phase2/deployment/systemd/check.py live
```

Detailed installation, recovery, logging, and rollback instructions are in `phase2/deployment/systemd/README.md`.

### Accessing the dashboard

With the Raspberry Pi and laptop on the same reachable network, open `http://<raspberry-pi-ip>:8000/` in the laptop browser. The IP used during development was `192.168.137.215`, assigned through a laptop Ethernet/Internet Connection Sharing setup; it may change on another network.

The backend is not configured for public Internet exposure. Use it on a trusted local network. Browser alert sounds must be enabled through a user interaction after opening the dashboard.

## REST and WebSocket interfaces

| Interface | Purpose |
| --- | --- |
| `GET /api/health` | Backend health |
| `GET /api/readings/latest` | Latest sensor reading |
| `GET /api/readings/history` | Recent sensor readings |
| `GET /api/ai/status` | AI worker/model status |
| `GET /api/ai/latest` | Latest AI result |
| `GET /api/ai/history` | AI prediction history |
| `GET /api/light/status` | Current lighting classification |
| `GET /api/light/history` | Lighting alert history |
| `/ws/readings` | Real-time sensor readings |
| `/ws/ai` | New AI prediction events |
| `/ws/light` | Lighting state changes |

## Testing and demonstration

Automated Windows testing reported **83 passing tests** after the notification sound enhancement. Raspberry Pi tests and live hardware demonstrations were also performed. The project was verified to:

- Read and store real sensor data.
- Trigger darkness and excessive-brightness alerts using the physical LDR.
- Display browser notifications and audible alerts.
- Automatically start after a reboot and a complete power cycle.
- Restart the publisher and backend after controlled process termination.

For a physical demonstration, power on the Raspberry Pi with the sensors connected, open the dashboard, cover the LDR to trigger darkness, then restore light. A phone flashlight can be used to demonstrate the brightness threshold. AI predictions use five-minute windows rather than immediate sensor changes.

## Data, permissions, and limitations

- Real runtime SQLite files and Python virtual environments are excluded from version control.
- External training data and its redistribution permissions should be reviewed before making this repository public. Dataset files are included for project reproducibility, but their license must be respected.
- The LDR is not calibrated in lux; thresholds are specific to this circuit and room setup.
- A brief PIR motion detection can set the current five-minute motion feature to 1, potentially making AI classifications sensitive to isolated movement.
- Notifications and sound require an open browser tab; sound requires explicit browser permission/user interaction.
- The local FastAPI deployment is intended for a trusted network, not direct Internet exposure.

## Further documentation

- `phase2/ai/README.md` — AI data and model workflow.
- `phase2/backend/README.md` — backend and API operation.
- `phase2/deployment/systemd/README.md` — startup, verification, and recovery.
