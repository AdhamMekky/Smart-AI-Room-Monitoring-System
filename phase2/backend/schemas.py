"""The JSON contract emitted by phase2/sensors/sensor_publisher.py."""

from datetime import datetime, timezone
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, model_validator


def as_utc(value: datetime) -> datetime:
    try:
        return value.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError("Timestamp outside UTC datetime range") from exc


Timestamp = Annotated[AwareDatetime, AfterValidator(as_utc)]


class Message(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, frozen=True)


class SensorStatus(Message):
    available: bool
    status: Literal["initializing", "warming_up", "ok", "error", "stale"]
    last_valid_at: Timestamp | None


class Sensors(Message):
    dht11: SensorStatus
    pir: SensorStatus
    ldr: SensorStatus


class Reading(Message):
    timestamp: Timestamp
    temperature: float | None
    humidity: Annotated[float, Field(ge=0, le=100)] | None
    motion: Annotated[int, Field(ge=0, le=1)] | None
    light: Annotated[int, Field(ge=0, le=1023)] | None
    voltage: Annotated[float, Field(ge=0, le=3.3)] | None
    sensors: Sensors

    @model_validator(mode="after")
    def check_availability(self) -> Self:
        for name, values in (
            ("dht11", (self.temperature, self.humidity)),
            ("pir", (self.motion,)),
            ("ldr", (self.light, self.voltage)),
        ):
            sensor = getattr(self.sensors, name)
            if sensor.available != (sensor.status == "ok"):
                raise ValueError(f"{name} status conflicts with availability")
            if sensor.available and sensor.last_valid_at is None:
                raise ValueError(f"{name} has no reading timestamp")
            if any((value is not None) != sensor.available for value in values):
                raise ValueError(f"{name} values conflict with availability")
        return self
