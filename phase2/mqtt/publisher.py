"""Send one JSON connection test and wait for the broker's acknowledgement."""

import argparse
import json
import sys
import time
from datetime import datetime, timezone

import paho.mqtt.client as mqtt


TOPIC = "smartroom/test"


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        raise ConnectionError(f"Broker rejected connection: {reason_code}")


def wait_for(client, ready, operation):
    """Process MQTT packets until the operation completes or times out."""
    deadline = time.monotonic() + 10
    while not ready():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {operation}")
        rc = client.loop(timeout=0.5)
        if rc != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError(mqtt.error_string(rc))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1883)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    try:
        client.connect(args.host, args.port)
        wait_for(client, client.is_connected, "broker connection")
        payload = json.dumps({
            "message_type": "connection_test",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "source": "smartroom-python-publisher",
            "message": "Hello from Python MQTT!",
        })
        info = client.publish(TOPIC, payload, qos=1, retain=False)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError(mqtt.error_string(info.rc))
        wait_for(client, info.is_published, "publish acknowledgement")
        print(f"Broker acknowledged {TOPIC}: {payload}")
    except KeyboardInterrupt:
        print("\nPublisher stopped.")
        return 130
    except (OSError, ValueError) as error:
        print(f"MQTT error at {args.host}:{args.port}: {error}", file=sys.stderr)
        return 1
    finally:
        client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
