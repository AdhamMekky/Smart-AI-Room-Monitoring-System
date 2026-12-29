import threading
import time

import board
import adafruit_dht
import spidev
from gpiozero import MotionSensor


stop_event = threading.Event()
print_lock = threading.Lock()


def print_sensor(message):
    with print_lock:
        print(message, flush=True)


def dht_worker(dht):
    while not stop_event.is_set():
        try:
            temperature = dht.temperature
            humidity = dht.humidity
            print_sensor(f"[DHT11] Temperature: {temperature} C | Humidity: {humidity}%")
        except RuntimeError as error:
            print_sensor(f"[DHT11] Reading failed: {error}")
        stop_event.wait(5)


def pir_worker(pir):
    print_sensor("[PIR] Initializing sensor...")
    if stop_event.wait(60):
        return
    print_sensor("[PIR] Sensor is ready!")
    while not stop_event.is_set():
        if pir.motion_detected:
            print_sensor("[PIR] Motion detected: 1")
        else:
            print_sensor("[PIR] No motion detected: 0")
        stop_event.wait(1)


def read_adc(spi, channel):
    result = spi.xfer2([1, (8 + channel) << 4, 0])
    return ((result[1] & 3) << 8) + result[2]


def ldr_worker(spi):
    while not stop_event.is_set():
        value = read_adc(spi, 0)
        voltage = value * 3.3 / 1023
        print_sensor(f"[LDR] Light value: {value}/1023 | Voltage: {voltage:.2f} V")
        stop_event.wait(1)


def main():
    dht = None
    pir = None
    spi = None
    threads = []

    try:
        dht = adafruit_dht.DHT11(board.D4, use_pulseio=True)
        pir = MotionSensor(17)
        spi = spidev.SpiDev()
        spi.open(0, 0)
        spi.max_speed_hz = 1000000

        print_sensor("Starting Smart Room Monitoring System...")
        threads = [
            threading.Thread(target=dht_worker, args=(dht,), name="DHT11-Thread"),
            threading.Thread(target=pir_worker, args=(pir,), name="PIR-Thread"),
            threading.Thread(target=ldr_worker, args=(spi,), name="LDR-Thread"),
        ]
        for thread in threads:
            thread.start()

        print_sensor("All sensor threads started!")
        while True:
            time.sleep(0.5)

    except KeyboardInterrupt:
        print_sensor("\nStopping monitoring system...")

    finally:
        stop_event.set()
        for thread in threads:
            if thread.is_alive():
                thread.join()
        if dht is not None:
            dht.exit()
        if pir is not None:
            pir.close()
        if spi is not None:
            spi.close()
        print_sensor("All sensor threads stopped safely.")


if __name__ == "__main__":
    main()
