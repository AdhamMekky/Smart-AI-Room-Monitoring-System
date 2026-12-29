"""Display JSON messages from the MQTT connection test until Ctrl+C."""

import argparse
import json
import sys

import paho.mqtt.client as mqtt


TOPIC = "smartroom/test"


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        raise ConnectionError(f"Broker rejected connection: {reason_code}")
    # Subscribe again after a reconnect.
    rc, _ = client.subscribe(TOPIC, qos=1)
    if rc != mqtt.MQTT_ERR_SUCCESS:
        raise ConnectionError(mqtt.error_string(rc))


def on_subscribe(client, userdata, mid, reason_codes, properties):
    if any(code.is_failure for code in reason_codes):
        raise ConnectionError(f"Broker rejected subscription to {TOPIC}")
    print(f"Subscribed to {TOPIC}. Press Ctrl+C to stop.", flush=True)


def on_message(client, userdata, message):
    try:
        payload = json.loads(message.payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        print(f"Ignoring invalid JSON on {message.topic}: {error}", file=sys.stderr)
        return
    print(f"Received on {message.topic}:\n{json.dumps(payload, indent=2)}", flush=True)


def on_disconnect(client, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        print(f"Disconnected: {reason_code}. Reconnecting...", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1883)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = on_message
    client.on_disconnect = on_disconnect
    try:
        client.connect(args.host, args.port)
        client.loop_forever()
    except KeyboardInterrupt:
        print("\nSubscriber stopped.")
    except (OSError, ValueError) as error:
        print(f"MQTT error at {args.host}:{args.port}: {error}", file=sys.stderr)
        return 1
    finally:
        client.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
