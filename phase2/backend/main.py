"""Run from the project root with python -m uvicorn phase2.backend.main:app --workers 1."""

import asyncio
import logging
import os
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Response, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from phase2.backend.ai_worker import AIWorker
from phase2.backend.light_monitor import LightMonitor
from phase2.backend.light_rules import LightConfig
from phase2.backend.mqtt_subscriber import Subscriber
from phase2.backend.readings_stream import CommittedStream, ReadingsStream
from phase2.database.ai_database import AIDatabase
from phase2.database.database import DEFAULT_PATH, Database
from phase2.database.light_database import LightDatabase


logger = logging.getLogger(__name__)
FRONTEND = Path(__file__).resolve().parents[1] / "frontend"

# Share a single producer if application lifespans overlap in this process.
# Each stream belongs to its own event loop. Never join a thread under this lock.
_ai_lock = threading.Lock()
_ai_workers: dict[Path, tuple[AIWorker, set[CommittedStream]]] = {}


@asynccontextmanager
async def _ai_lifespan(app: FastAPI, database: AIDatabase):
    try:
        await asyncio.to_thread(database.initialize)
    except sqlite3.Error:
        # The AI worker retries initialization. Keep sensor ingestion available.
        logger.exception("AI storage initialization failed, worker will retry")

    stream = CommittedStream(queue_size=16)  # Room for a 12-window recovery burst.
    app.state.ai_stream = stream
    with _ai_lock:
        if database.path in _ai_workers:
            worker, streams = _ai_workers[database.path]
            streams.add(stream)
        else:
            streams = {stream}

            def notify(row):
                with _ai_lock:
                    targets = tuple(streams)
                for target in targets:
                    target.saved(row)

            worker = AIWorker(AIDatabase(database.path, on_saved=notify))
            worker.start()
            _ai_workers[database.path] = worker, streams
    app.state.ai_worker = worker
    try:
        yield
    finally:
        with _ai_lock:
            streams.discard(stream)
            last = not streams
            if last:
                del _ai_workers[database.path]
        stream.close()
        if last:
            await asyncio.to_thread(worker.stop)


def create_app(db_path: Path | None = None, *, mqtt_port: int = 1883) -> FastAPI:
    database = Database(db_path or Path(os.getenv("SMARTROOM_DB_PATH", DEFAULT_PATH)).expanduser())
    ai_database = AIDatabase(database.path)
    light_database = LightDatabase(database.path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await asyncio.to_thread(database.initialize)
        except (OSError, sqlite3.Error) as exc:
            raise RuntimeError(f"Cannot initialize SQLite at {database.path}: {exc}") from exc
        stream = ReadingsStream()
        app.state.stream = stream
        light_stream = app.state.light_stream = CommittedStream()
        light = app.state.light = await asyncio.to_thread(
            LightMonitor, LightConfig.from_env(), light_database, light_stream.saved
        )

        def committed(reading):
            light.saved(reading)
            stream.saved(reading)

        subscriber = Subscriber(database, mqtt_port, on_saved=committed, on_gap=light.disconnected)
        app.state.subscriber = subscriber
        light.start()
        try:
            subscriber.start()
            async with _ai_lifespan(app, ai_database):
                yield
        finally:
            try:
                await asyncio.to_thread(subscriber.stop)
            finally:
                try:
                    await asyncio.to_thread(light.stop)
                finally:
                    stream.close()
                    light_stream.close()

    app = FastAPI(title="Smart Room Sensor API", lifespan=lifespan)
    app.mount("/assets", StaticFiles(directory=FRONTEND / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    async def dashboard():
        return FileResponse(FRONTEND / "index.html")

    @app.websocket("/ws/readings")
    async def live_readings(socket: WebSocket):
        await app.state.stream.serve(socket)

    @app.websocket("/ws/ai")
    async def live_ai(socket: WebSocket):
        await app.state.ai_stream.serve(socket)

    @app.websocket("/ws/light")
    async def live_light(socket: WebSocket):
        await app.state.light_stream.serve(socket)

    @app.get("/api/light/status")
    def light_status():
        return app.state.light.status()

    @app.get("/api/light/history")
    def light_history(limit: int = Query(default=50, ge=1, le=500)):
        return light_database.history(limit)

    @app.exception_handler(sqlite3.Error)
    async def database_error(request, exc):
        logger.error("SQLite query failed: %s", exc)
        return JSONResponse(status_code=503, content={"detail": "Database unavailable"})

    # FastAPI runs synchronous route functions in its worker thread pool.
    @app.get("/api/health")
    def health(response: Response):
        subscriber = app.state.subscriber
        connected = subscriber.connected.is_set()
        subscribed = subscriber.subscribed.is_set()
        try:
            database.check()
            db_ok = subscriber.writer.is_alive() and not subscriber.write_failed.is_set()
        except sqlite3.Error:
            db_ok = False
        if not db_ok:
            response.status_code = 503
        return {
            "status": "ok" if db_ok and connected and subscribed else "degraded",
            "mqtt_connected": connected,
            "mqtt_subscribed": subscribed,
            "database": "ok" if db_ok else "unavailable",
        }

    @app.get("/api/readings/latest")
    def latest():
        rows = database.recent(1)
        if not rows:
            raise HTTPException(status_code=404, detail="No readings stored yet")
        return rows[0]

    @app.get("/api/readings/history")
    def history(limit: int = Query(default=100, ge=1, le=500)):
        return database.recent(limit)

    @app.get("/api/ai/status")
    def ai_status():
        worker = app.state.ai_worker
        model_status = worker.model_status
        return {
            "worker_running": worker.is_alive(),
            "worker_retrying": worker.retrying.is_set(),
            "model_status": model_status,
            "model_available": model_status == "available",
            "grace_seconds": worker.grace.total_seconds(),
            "latest": ai_database.latest(),
        }

    @app.get("/api/ai/latest")
    def ai_latest():
        row = ai_database.latest()
        if row is None:
            raise HTTPException(status_code=404, detail="No AI windows stored yet")
        return row

    @app.get("/api/ai/history")
    def ai_history(limit: int = Query(default=50, ge=1, le=500)):
        return ai_database.history(limit)

    return app


app = create_app()
