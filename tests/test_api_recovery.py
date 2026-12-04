import asyncio
import datetime as dt
import io
import threading
import time
from starlette.datastructures import UploadFile
from fastapi.testclient import TestClient
from scanner import api
from scanner.service import review_result


def setup(monkeypatch):
    monkeypatch.setattr(api, 'API_KEY', 'test-only-key')
    monkeypatch.setattr(api, '_pending', 0)
    monkeypatch.setattr(api, '_lane', asyncio.Semaphore(1))
    api._jobs.clear()


def test_async_contract_and_test_callback_suppression(monkeypatch):
    setup(monkeypatch)
    monkeypatch.setattr(api, 'run_scan', lambda *args, **kwargs: review_result('test', True))
    calls = []
    monkeypatch.setattr(api, '_callback', lambda *args: calls.append(args))
    monkeypatch.setenv('SCANNER_CALLBACK_HOSTS', 'callback.example.invalid')
    with TestClient(api.app) as client:
        r = client.post('/scan', headers={'x-api-key': 'test-only-key'}, files={'files': ('test.pdf', b'test')}, data={'application_id': 'test', 'is_test': 'true', 'callback_url': 'https://callback.example.invalid/scan'})
        assert r.status_code == 202
        jid = r.json()['job_id']
        for _ in range(30):
            p = client.get('/scan/' + jid, headers={'x-api-key': 'test-only-key'})
            if p.status_code == 200:
                break
            time.sleep(.01)
        assert p.json()['state'] == 'done'
        assert p.json()['result']['next_screen'] == 'review' and p.json()['result']['is_test'] is True
        assert not calls


def test_unauthorized_and_invalid_date(monkeypatch):
    setup(monkeypatch)
    with TestClient(api.app) as client:
        assert client.post('/scan', files={'files': ('x.pdf', b'x')}).status_code == 401
        assert client.post('/scan', headers={'x-api-key': 'test-only-key'}, files={'files': ('x.pdf', b'x')}, data={'today': 'bad'}).status_code == 422
        assert api._pending == 0


def test_busy_scanner_returns_pollable_review_without_reading_files(monkeypatch):
    setup(monkeypatch)
    monkeypatch.setattr(api, '_pending', api.MAX_PENDING)
    async def forbidden(*args):
        raise AssertionError('should not load upload bytes while overloaded')
    monkeypatch.setattr(api, '_read', forbidden)
    with TestClient(api.app) as client:
        r = client.post('/scan', headers={'x-api-key': 'test-only-key'}, files={'files': ('x.pdf', b'x')})
        assert r.status_code == 202
        p = client.get('/scan/' + r.json()['job_id'], headers={'x-api-key': 'test-only-key'})
        assert p.status_code == 200 and p.json()['result']['error'] == 'scanner_busy'


def test_restart_or_expired_job_is_neutral_not_a_poll_error(monkeypatch):
    setup(monkeypatch)
    with TestClient(api.app) as client:
        r = client.get('/scan/' + 'a' * 32, headers={'x-api-key': 'test-only-key'})
        assert r.status_code == 200 and r.json()['state'] == 'done'
        assert r.json()['result']['next_screen'] == 'review'
        assert r.json()['result']['error'] == 'job_unavailable'


def test_gc_does_not_delete_active_jobs():
    api._jobs.clear()
    api._jobs['active'] = {'state': 'running', 't': 0}
    api._jobs['old_done'] = {'state': 'done', 't': 0}
    api._gc()
    assert 'active' in api._jobs and 'old_done' not in api._jobs
    api._jobs.clear()


def test_timeout_never_clears_reader_input_early(monkeypatch):
    setup(monkeypatch)
    started, finish = threading.Event(), threading.Event()
    evidence = []
    def slow(blobs, *args, **kwargs):
        started.set()
        finish.wait(1)
        evidence.append(blobs[0][1])
        return review_result('test', True)
    monkeypatch.setattr(api, 'run_scan', slow)
    async def run():
        assert api._reserve()
        blobs = [('test.pdf', b'preserved')]
        task = asyncio.create_task(api._execute(blobs, ('test', '', '', '', None, True), time.monotonic() + .05))
        r = await task
        assert started.is_set() and r['error'] == 'scan_timeout'
        assert blobs and api._pending == 1
        finish.set()
        for _ in range(100):
            if api._pending == 0:
                break
            await asyncio.sleep(.01)
        assert evidence == [b'preserved'] and not blobs and api._pending == 0
    asyncio.run(run())


def test_upload_count_not_silently_truncated():
    files = [UploadFile(io.BytesIO(b'x'), filename='x.pdf') for _ in range(api.MAX_FILES + 1)]
    async def run():
        try:
            await api._read(files)
            assert False
        except api.HTTPException as e:
            assert e.status_code == 413
    asyncio.run(run())
