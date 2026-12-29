"""Publish the Raspberry Pi's latest real sensor readings every two seconds."""

import json
import logging
import math
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timezone

import adafruit_dht
import board
import paho.mqtt.client as mqtt
import spidev
from gpiozero import MotionSensor


BROKER = "127.0.0.1"
PORT = 1883
TOPIC = "smartroom/sensors"
PUBLISH_INTERVAL = 2
PERIODS = {"dht11": 5, "pir": 1, "ldr": 1}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class SensorState:
    """Keep the last good sample even when the latest attempt fails."""

    def __init__(self):
        self.lock = threading.Lock()
        self.status = {name: "initializing" for name in PERIODS}
        self.latest = {}

    def set_status(self, name, status):
        with self.lock:
            self.status[name] = status

    def record(self, name, values):
        with self.lock:
            self.latest[name] = (time.monotonic(), utc_now(), values)
            self.status[name] = "ok"

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            payload = {
                "timestamp": utc_now(),
                "temperature": None, "humidity": None, "motion": None,
                "light": None, "voltage": None, "sensors": {},
            }
            for name, period in PERIODS.items():
                status = self.status[name]
                sample = self.latest.get(name)
                if status == "ok" and now - sample[0] > 2 * period:
                    status = "stale"
                if status == "ok":
                    payload.update(sample[2])
                payload["sensors"][name] = {
                    "available": status == "ok",
                    "status": status,
                    "last_valid_at": sample[1] if sample else None,
                }
            return payload


def open_dht11(resources):
    dht = adafruit_dht.DHT11(board.D4, use_pulseio=True)
    resources.callback(dht.exit)

    def read():
        temperature = dht.temperature
        humidity = dht.humidity
        if temperature is None or not math.isfinite(temperature):
            raise ValueError("Invalid DHT11 temperature")
        if humidity is None or not 0 <= humidity <= 100:
            raise ValueError("Invalid DHT11 humidity")
        return {"temperature": temperature, "humidity": humidity}

    return read


def open_pir(resources):
    pir = MotionSensor(17)
    resources.callback(pir.close)

    def read():
        # This is a live PIR state, not a five-minute activity indicator.
        return {"motion": int(pir.motion_detected)}

    return read


def open_ldr(resources):
    spi = spidev.SpiDev()
    resources.callback(spi.close)
    spi.open(0, 0)
    spi.max_speed_hz = 1_000_000

    def read():
        # Single-ended MCP3008 channel 0 on SPI0 CE0, with a 3.3 V reference.
        result = spi.xfer2([1, 8 << 4, 0])
        value = ((result[1] & 3) << 8) + result[2]
        return {"light": value, "voltage": round(value * 3.3 / 1023, 2)}

    return read


def sensor_worker(name, open_sensor, state, stop):
    period = PERIODS[name]
    while not stop.is_set():
        try:
            with ExitStack() as resources:
                read = open_sensor(resources)
                if name == "pir":
                    state.set_status(name, "warming_up")
                    logging.info("PIR warming up for 60 seconds")
                    if stop.wait(60):
                        return
                while not stop.is_set():
                    started = time.monotonic()
                    try:
                        values = read()
                    except (RuntimeError, ValueError) as error:
                        state.set_status(name, "error")
                        logging.warning("%s read failed: %s", name, error)
                    else:
                        state.record(name, values)
                    stop.wait(max(0, started + period - time.monotonic()))
        except Exception as error:
            # Isolate GPIO/SPI setup and driver failures to this worker.
            state.set_status(name, "error")
            logging.warning("%s unavailable: %s. Retrying in 5 seconds.", name, error)
            stop.wait(5)


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        logging.error("MQTT connection rejected: %s", reason_code)
    else:
        logging.info("Connected to %s:%s, publishing to %s", BROKER, PORT, TOPIC)


def on_connect_fail(client, userdata):
    logging.warning("Cannot reach MQTT broker. Retrying...")


def on_disconnect(client, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        logging.warning("MQTT disconnected: %s. Reconnecting...", reason_code)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    state = SensorState()
    stop = threading.Event()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_connect_fail = on_connect_fail
    client.on_disconnect = on_disconnect
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    threads = [
        threading.Thread(target=sensor_worker, name=name, args=(name, opener, state, stop))
        for name, opener in (("dht11", open_dht11), ("pir", open_pir), ("ldr", open_ldr))
    ]

    try:
        for thread in threads:
            thread.start()
        client.connect_async(BROKER, PORT)
        client.loop_start()
        while not stop.wait(PUBLISH_INTERVAL):
            if not client.is_connected():
                continue
            payload = json.dumps(state.snapshot(), allow_nan=False)
            # Live snapshots only. Do not queue old telemetry across outages.
            try:
                info = client.publish(TOPIC, payload, qos=0, retain=False)
            except OSError as error:
                logging.warning("MQTT socket error: %s", error)
                continue
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                logging.warning("Publish failed: %s", mqtt.error_string(info.rc))
    except KeyboardInterrupt:
        logging.info("Stopping sensor publisher...")
    finally:
        stop.set()
        for thread in threads:
            if thread.is_alive():
                thread.join()
        client.disconnect()
        client.loop_stop()
        logging.info("Sensor publisher stopped.")


if __name__ == "__main__":
    main()
