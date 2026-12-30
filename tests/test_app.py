"""M1 tests: mocked ASR, no network, no real API cost.

Covers PRD AC-01 (dedupe / retry / state flow / expiry) and the
by-client lookup that AC-02's frontend retry fix depends on.
"""

import asyncio
import tempfile
import time
from pathlib import Path

import httpx
import pytest

import app as app_module


def post_audio(client, client_task_id="task-1", content=b"fake-audio-bytes"):
    return client.post(
        "/api/transcribe",
        files={"file": ("recording.m4a", content, "audio/mp4")},
        data={"client_task_id": client_task_id},
    )


@pytest.fixture
def noop_process(monkeypatch):
    calls = []

    async def fake_process(job):
        calls.append(job.job_id)

    monkeypatch.setattr(app_module, "process_job", fake_process)
    return calls


# --- basic routes -----------------------------------------------------------

def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_home_serves_page(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "录音转文字" in resp.text


def test_missing_job_404(client):
    assert client.get("/api/transcribe/nope").status_code == 404
    assert client.get("/api/client-tasks/nope").status_code == 404


# --- upload validation ------------------------------------------------------

def test_empty_upload_rejected(client, noop_process):
    resp = post_audio(client, content=b"")
    assert resp.status_code == 400


def test_oversized_upload_rejected(client, noop_process, monkeypatch):
    monkeypatch.setattr(app_module, "MAX_UPLOAD_BYTES", 10)
    resp = post_audio(client, content=b"x" * 100)
    assert resp.status_code == 413


def test_long_client_task_id_rejected(client, noop_process):
    resp = post_audio(client, client_task_id="x" * 101)
    assert resp.status_code == 400


# --- dedupe + by-client lookup ----------------------------------------------

def test_same_client_task_id_dedupes(client, noop_process):
    first = post_audio(client, client_task_id="dup-1")
    second = post_audio(client, client_task_id="dup-1")
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["job_id"] == second.json()["job_id"]
    assert len(app_module.JOBS) == 1
    assert len(noop_process) == 1  # process_job spawned exactly once


def test_by_client_lookup_finds_job(client, noop_process):
    created = post_audio(client, client_task_id="lookup-1").json()
    resp = client.get("/api/client-tasks/lookup-1")
    assert resp.status_code == 200
    assert resp.json()["job_id"] == created["job_id"]
    assert resp.json()["filename"] == "recording.m4a"


# --- process_job state flow (mocked ASR) -------------------------------------

def make_job(tmp_path, chunk_count=2):
    temp_directory = tempfile.TemporaryDirectory(prefix="test-job-")
    workdir = Path(temp_directory.name)
    source = workdir / "source.m4a"
    source.write_bytes(b"fake")
    chunks = []
    for i in range(chunk_count):
        chunk = workdir / f"chunk_{i:04d}.wav"
        chunk.write_bytes(b"fake-wav")
        chunks.append(chunk)
    job = app_module.TranscriptionJob(
        job_id="job-test",
        client_task_id="task-test",
        filename="recording.m4a",
        started_at=time.monotonic(),
        workdir=workdir,
        source=source,
        temp_directory=temp_directory,
    )
    return job, chunks


def run_job(job):
    asyncio.run(app_module.process_job(job))


def test_process_job_success(tmp_path, monkeypatch):
    job, chunks = make_job(tmp_path, chunk_count=2)
    monkeypatch.setattr(app_module, "convert_and_split", lambda s, w: chunks)

    async def fake_asr(client, chunk):
        return {"text": f"text of {chunk.name}"}

    monkeypatch.setattr(app_module, "transcribe_chunk", fake_asr)
    run_job(job)
    assert job.status == "completed"
    assert job.phase == "completed"
    assert app_module.result_text(job) == "text of chunk_0000.wav\n\ntext of chunk_0001.wav"
    assert not job.workdir.exists()  # temp audio cleaned up


def test_process_job_retries_retryable_then_succeeds(tmp_path, monkeypatch):
    job, chunks = make_job(tmp_path, chunk_count=1)
    monkeypatch.setattr(app_module, "convert_and_split", lambda s, w: chunks)
    attempts = {"n": 0}

    async def flaky_asr(client, chunk):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise app_module.ASRResponseError(429, "rate limited")
        return {"text": "finally"}

    monkeypatch.setattr(app_module, "transcribe_chunk", flaky_asr)
    run_job(job)
    assert job.status == "completed"
    assert job.retry_count == 2
    assert app_module.result_text(job) == "finally"


def test_process_job_non_retryable_stops_and_keeps_partial(tmp_path, monkeypatch):
    job, chunks = make_job(tmp_path, chunk_count=2)
    monkeypatch.setattr(app_module, "convert_and_split", lambda s, w: chunks)

    async def asr(client, chunk):
        if chunk.name == "chunk_0001.wav":
            raise app_module.ASRResponseError(400, "bad request")
        return {"text": "first chunk ok"}

    monkeypatch.setattr(app_module, "transcribe_chunk", asr)
    run_job(job)
    assert job.status == "failed"
    assert app_module.result_text(job) == "first chunk ok"
    assert 2 in job.failed_chunks


def test_process_job_gives_up_after_max_attempts(tmp_path, monkeypatch):
    job, chunks = make_job(tmp_path, chunk_count=1)
    monkeypatch.setattr(app_module, "convert_and_split", lambda s, w: chunks)
    attempts = {"n": 0}

    async def always_down(client, chunk):
        attempts["n"] += 1
        raise httpx.ConnectError("down", request=httpx.Request("POST", "https://x"))

    monkeypatch.setattr(app_module, "transcribe_chunk", always_down)
    run_job(job)
    assert job.status == "failed"
    assert attempts["n"] == app_module.MAX_CHUNK_ATTEMPTS
    assert "连续失败" in (job.error or "")


# --- expiry cleanup -----------------------------------------------------------

def test_expired_jobs_removed(tmp_path):
    job, _ = make_job(tmp_path, chunk_count=1)
    job.finished_at = time.monotonic() - app_module.JOB_RETENTION_SECONDS - 10
    app_module.JOBS[job.job_id] = job
    app_module.CLIENT_TASK_JOBS[job.client_task_id] = job.job_id
    app_module.CLIENT_TASK_LOCKS[job.client_task_id] = asyncio.Lock()

    app_module.remove_expired_jobs()

    assert job.job_id not in app_module.JOBS
    assert job.client_task_id not in app_module.CLIENT_TASK_JOBS
    assert job.client_task_id not in app_module.CLIENT_TASK_LOCKS
    job.temp_directory.cleanup()


def test_unfinished_jobs_not_expired(tmp_path):
    job, _ = make_job(tmp_path, chunk_count=1)
    job.finished_at = None
    app_module.JOBS[job.job_id] = job
    app_module.remove_expired_jobs()
    assert job.job_id in app_module.JOBS
    job.temp_directory.cleanup()


# --- real FFmpeg conversion (skipped without ffmpeg) ---------------------------

def test_convert_and_split_real_ffmpeg(tmp_path):
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    source = tmp_path / "tone.m4a"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-c:a", "aac", str(source)],
        check=True,
    )
    chunks = app_module.convert_and_split(source, tmp_path)
    assert len(chunks) == 1
    assert chunks[0].stat().st_size > 0


# --- retry classification ------------------------------------------------------

@pytest.mark.parametrize(
    "exc,expected",
    [
        (app_module.ASRResponseError(429, ""), True),
        (app_module.ASRResponseError(503, ""), True),
        (app_module.ASRResponseError(400, ""), False),
        (app_module.ASRResponseError(401, ""), False),
        (app_module.InvalidASRResponse("bad json"), True),
        (ValueError("nope"), False),
    ],
)
def test_retryable_classification(exc, expected):
    assert app_module.retryable_error(exc) is expected
