"""Embedding inference must not monopolize the HTTP event loop."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from fastapi.testclient import TestClient


def test_health_remains_responsive_during_embedding(monkeypatch):
    import router
    entered, release = Event(), Event()

    def slow_embedding(text):
        entered.set()
        release.wait(timeout=5)
        return {"route": "simple", "model": "test", "latency_ms": 1}

    monkeypatch.setattr(router, "classify_request", slow_embedding)
    with TestClient(router.app) as client, ThreadPoolExecutor(2) as pool:
        inference = pool.submit(client.post, '/classify', json={"text": "test"})
        assert entered.wait(timeout=2)
        try:
            health = pool.submit(client.get, '/health')
            assert health.result(timeout=2).status_code == 200
        finally:
            release.set()
        assert inference.result(timeout=2).status_code == 200
