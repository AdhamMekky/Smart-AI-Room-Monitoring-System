"""Bounded delivery of committed SQLite results from a writer to many browsers."""

import asyncio
import threading
from collections import deque
from contextlib import suppress

from fastapi import WebSocket, WebSocketDisconnect

from phase2.backend.schemas import Reading


class CommittedStream:
    def __init__(self, *, queue_size=8):
        self.loop = asyncio.get_running_loop()
        self.queue_size = queue_size
        self.clients: set[asyncio.Queue] = set()
        self._lock = threading.Lock()
        self._pending = deque(maxlen=120)
        self._closed = False

    def saved(self, item):
        """Called on the writer thread. Schedule at most one pending loop callback."""
        with self._lock:
            if self._closed:
                return
            self._pending.append(item)
            if len(self._pending) == 1:
                self.loop.call_soon_threadsafe(self._flush)

    @staticmethod
    def _serialize(item: dict) -> dict:
        return item

    def _flush(self):
        with self._lock:
            batch = list(self._pending)
            self._pending.clear()
        for item in batch:
            data = self._serialize(item)
            for queue in tuple(self.clients):
                if queue.full():
                    # Close this slow stream. On reconnect the dashboard backfills via REST.
                    self._finish(queue, 1013)
                else:
                    queue.put_nowait(data)

    def _finish(self, queue, code):
        self.clients.discard(queue)
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait(code)

    def close(self):
        with self._lock:
            self._closed = True
            self._pending.clear()
        for queue in tuple(self.clients):
            self._finish(queue, 1001)

    async def serve(self, socket: WebSocket):
        await socket.accept()
        if self._closed:
            await socket.close(code=1001)
            return
        queue = asyncio.Queue(maxsize=self.queue_size)
        self.clients.add(queue)

        async def send():
            while True:
                item = await queue.get()
                if isinstance(item, int):
                    return item
                await asyncio.wait_for(socket.send_json(item), timeout=5)

        async def receive():
            # Observe disconnects even when no new results arrive.
            while (await socket.receive())["type"] != "websocket.disconnect":
                pass

        sender = asyncio.create_task(send())
        receiver = asyncio.create_task(receive())
        tasks = (sender, receiver)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if receiver in done:
                return
            code = sender.result()
        except TimeoutError:
            code = 1013
        except (WebSocketDisconnect, OSError):
            return
        finally:
            self.clients.discard(queue)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        with suppress(TimeoutError, WebSocketDisconnect, OSError, RuntimeError):
            await asyncio.wait_for(socket.close(code=code), timeout=2)


class ReadingsStream(CommittedStream):
    @staticmethod
    def _serialize(reading: Reading) -> dict:
        data = reading.model_dump(mode="json")
        # Match the fixed-width UTC timestamp returned by Database.recent.
        data["timestamp"] = reading.timestamp.isoformat(timespec="microseconds")
        return data
