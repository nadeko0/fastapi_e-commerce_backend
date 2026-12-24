"""The readiness check when PostgreSQL stops answering but its connections stay
up (a paused container, a frozen host).

A proxy in this process stands between the application's engine and the test
database and stops forwarding on demand.
"""
import asyncio
import contextlib
import socket
import threading
import time

import pytest
from conftest import engine, requires_postgres
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import database, probes

pytestmark = [requires_postgres, pytest.mark.timing_sensitive]


class FreezableProxy:
    def __init__(self, host, port):
        self.target = (host, port)
        self.running = threading.Event()
        self.running.set()
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                left, _ = self.server.accept()
            except OSError:
                return
            right = socket.create_connection(self.target)
            for source, sink in ((left, right), (right, left)):
                threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    def _pump(self, source, sink):
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                self.running.wait()
                sink.sendall(data)
        for end in (source, sink):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)
        source.close()


def test_the_database_check_keeps_its_time_limit_on_a_pooled_connection(monkeypatch):
    proxy = FreezableProxy(engine.url.host, engine.url.port)
    url = engine.url.set(host="127.0.0.1", port=proxy.port)
    kwargs = {**database._engine_kwargs,
              "connect_args": database._build_connect_args(url.render_as_string(hide_password=False))}

    async def scenario():
        behind_proxy = create_async_engine(url, **kwargs)
        monkeypatch.setattr(database, "AsyncSessionLocal", async_sessionmaker(bind=behind_proxy))
        assert await probes.database_is_up(2.0), "the connection is in the pool now"

        proxy.running.clear()
        start = time.monotonic()
        up = await probes.database_is_up(0.5)
        took = time.monotonic() - start

        proxy.running.set()
        # The query left behind ends by itself once the server answers again.
        others = asyncio.all_tasks() - {asyncio.current_task()}
        if others:
            await asyncio.wait(others, timeout=15)
        up_again = await probes.database_is_up(2.0)
        await behind_proxy.dispose()
        return up, took, up_again

    try:
        up, took, up_again = asyncio.run(scenario())
    finally:
        proxy.server.close()

    assert up is False
    assert took < 1.5, f"answered after {took:.1f} s"
    assert up_again is True
