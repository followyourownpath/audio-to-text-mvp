import asyncio
import os
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse

load_dotenv()

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_ASR_URL = "https://api.deepseek.com/v1/tools/asr"
FFMPEG = os.getenv("FFMPEG_PATH", "ffmpeg")
MAX_UPLOAD_BYTES = 500 * 1024 * 1024  # Local MVP cap: 500 MiB
CHUNK_SECONDS = 110  # Keep below DeepSeek's 120-second per-request limit
MAX_CHUNK_ATTEMPTS = 5  # Includes the first request
RETRY_BACKOFF_SECONDS = (1, 2, 4, 8)
JOB_RETENTION_SECONDS = 60 * 60

app = FastAPI(title="Audio to Text MVP")


@dataclass
class TranscriptionJob:
    job_id: str
    client_task_id: str
    filename: str
    started_at: float
    workdir: Path
    source: Path
    temp_directory: tempfile.TemporaryDirectory
    status: str = "processing"
    phase: str = "converting"
    total_chunks: int = 0
    current_chunk: int = 0
    current_attempt: int = 0
    retry_count: int = 0
    results: dict[int, str] = field(default_factory=dict)
    failed_chunks: set[int] = field(default_factory=set)
    error: str | None = None
    finished_at: float | None = None


JOBS: dict[str, TranscriptionJob] = {}
CLIENT_TASK_JOBS: dict[str, str] = {}
CLIENT_TASK_LOCKS: dict[str, asyncio.Lock] = {}


@app.get("/", response_class=HTMLResponse)
async def home() -> str:
    return Path(__file__).with_name("index.html").read_text(encoding="utf-8")


def run_ffmpeg(args: list[str]) -> None:
    try:
        result = subprocess.run(args, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=500,
            detail="找不到 FFmpeg。请先安装 FFmpeg，或设置 FFMPEG_PATH。",
        ) from exc
    if result.returncode != 0:
        message = (result.stderr or "FFmpeg 转换失败")[-2000:]
        raise HTTPException(status_code=422, detail=f"音频转换失败：{message}")


def convert_and_split(source: Path, workdir: Path) -> list[Path]:
    """Convert any FFmpeg-readable audio to 16 kHz mono 16-bit PCM WAV chunks."""
    pattern = workdir / "chunk_%04d.wav"
    run_ffmpeg([
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        "-f", "segment", "-segment_time", str(CHUNK_SECONDS),
        "-reset_timestamps", "1", "-segment_format", "wav",
        str(pattern),
    ])
    chunks = sorted(workdir.glob("chunk_*.wav"))
    if not chunks:
        raise HTTPException(status_code=422, detail="没有从文件中读取到可识别的音轨。")
    for chunk in chunks:
        if chunk.stat().st_size > 8 * 1024 * 1024:
            raise HTTPException(
                status_code=422,
                detail=f"音频片段超过 8 MiB：{chunk.name}。请降低切片时长后重试。",
            )
    return chunks


class ASRResponseError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"DeepSeek 返回 HTTP {status_code}: {detail}")
        self.status_code = status_code

    @property
    def retryable(self) -> bool:
        return self.status_code in {408, 409, 425, 429} or self.status_code >= 500


class InvalidASRResponse(RuntimeError):
    pass


async def transcribe_chunk(client: httpx.AsyncClient, chunk: Path) -> dict[str, Any]:
    with chunk.open("rb") as audio:
        response = await client.post(
            DEEPSEEK_ASR_URL,
            headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}"},
            files={"file": (chunk.name, audio, "audio/wav")},
        )
    if response.is_error:
        try:
            detail = response.json()
        except ValueError:
            detail = response.text[:1000]
        raise ASRResponseError(response.status_code, str(detail)[:1200])
    try:
        data = response.json()
    except ValueError as exc:
        raise InvalidASRResponse("DeepSeek 返回的内容不是有效 JSON。") from exc
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        raise InvalidASRResponse("DeepSeek 返回内容缺少 text 字段。")
    return data


def result_text(job: TranscriptionJob) -> str:
    return "\n\n".join(
        job.results[index]
        for index in sorted(job.results)
        if job.results[index]
    )


def retryable_error(exc: Exception) -> bool:
    if isinstance(exc, ASRResponseError):
        return exc.retryable
    return isinstance(exc, (httpx.TransportError, httpx.TimeoutException, InvalidASRResponse))


async def process_job(job: TranscriptionJob) -> None:
    try:
        chunks = await asyncio.to_thread(convert_and_split, job.source, job.workdir)
        job.total_chunks = len(chunks)
        job.phase = "recognizing"

        timeout = httpx.Timeout(650.0, connect=30.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for index, chunk in enumerate(chunks, start=1):
                job.current_chunk = index
                succeeded = False

                for attempt in range(1, MAX_CHUNK_ATTEMPTS + 1):
                    job.current_attempt = attempt
                    job.phase = "recognizing" if attempt == 1 else "retrying"
                    try:
                        response = await transcribe_chunk(client, chunk)
                    except Exception as exc:
                        job.failed_chunks.add(index)
                        message = str(exc).strip() or exc.__class__.__name__
                        job.error = message[:1500]
                        if not retryable_error(exc) or attempt == MAX_CHUNK_ATTEMPTS:
                            if attempt == MAX_CHUNK_ATTEMPTS and retryable_error(exc):
                                job.error = f"第 {index}/{job.total_chunks} 段连续失败 {MAX_CHUNK_ATTEMPTS} 次，已停止。原因：{job.error}"
                            else:
                                job.error = f"第 {index}/{job.total_chunks} 段识别失败，已停止重试。原因：{job.error}"
                            job.status = "failed"
                            job.phase = "failed"
                            return

                        job.retry_count += 1
                        delay = RETRY_BACKOFF_SECONDS[attempt - 1]
                        job.error = f"第 {index}/{job.total_chunks} 段暂时失败，{delay} 秒后重试。原因：{message[:500]}"
                        await asyncio.sleep(delay)
                        continue

                    job.results[index] = response["text"].strip()
                    job.failed_chunks.discard(index)
                    job.error = None
                    succeeded = True
                    break

                if not succeeded:
                    job.status = "failed"
                    job.phase = "failed"
                    return

        job.status = "completed"
        job.phase = "completed"
        job.error = None
    except HTTPException as exc:
        job.status = "failed"
        job.phase = "failed"
        job.error = str(exc.detail)
    except Exception as exc:
        job.status = "failed"
        job.phase = "failed"
        job.error = f"处理失败：{str(exc)[:1500]}"
    finally:
        job.finished_at = time.monotonic()
        job.temp_directory.cleanup()


def remove_expired_jobs() -> None:
    now = time.monotonic()
    expired_ids = [
        job_id
        for job_id, job in JOBS.items()
        if job.finished_at is not None and now - job.finished_at > JOB_RETENTION_SECONDS
    ]
    for job_id in expired_ids:
        JOBS.pop(job_id, None)
    if expired_ids:
        expired_set = set(expired_ids)
        for client_task_id, job_id in list(CLIENT_TASK_JOBS.items()):
            if job_id in expired_set:
                CLIENT_TASK_JOBS.pop(client_task_id, None)
                CLIENT_TASK_LOCKS.pop(client_task_id, None)


def job_snapshot(job: TranscriptionJob) -> dict[str, Any]:
    elapsed = time.monotonic() - job.started_at
    return {
        "job_id": job.job_id,
        "filename": job.filename,
        "status": job.status,
        "phase": job.phase,
        "total_chunks": job.total_chunks,
        "succeeded_chunks": len(job.results),
        "failed_chunks": len(job.failed_chunks),
        "retry_count": job.retry_count,
        "current_chunk": job.current_chunk,
        "current_attempt": job.current_attempt,
        "elapsed_seconds": max(0, int(elapsed)),
        "text": result_text(job),
        "error": job.error,
    }


@app.post("/api/transcribe")
async def transcribe(
    file: UploadFile = File(...),
    client_task_id: str = Form(...),
) -> dict[str, str]:
    if not DEEPSEEK_API_KEY:
        raise HTTPException(status_code=500, detail="尚未配置 DEEPSEEK_API_KEY。请在 .env 文件中填写。")
    if len(client_task_id) > 100:
        raise HTTPException(status_code=400, detail="无效的任务标识。")

    remove_expired_jobs()
    client_lock = CLIENT_TASK_LOCKS.setdefault(client_task_id, asyncio.Lock())
    async with client_lock:
        existing_job_id = CLIENT_TASK_JOBS.get(client_task_id)
        if existing_job_id and existing_job_id in JOBS:
            existing_job = JOBS[existing_job_id]
            await file.close()
            return {"job_id": existing_job_id, "filename": existing_job.filename}

        filename = Path(file.filename or "recording").name
        suffix = Path(filename).suffix or ".audio"
        temp_directory = tempfile.TemporaryDirectory(prefix="audio-to-text-")
        workdir = Path(temp_directory.name)
        source = workdir / f"source{suffix}"
        total = 0
        try:
            with source.open("wb") as destination:
                while True:
                    block = await file.read(1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    if total > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="录音文件超过本地 MVP 的 500 MiB 上传上限。")
                    destination.write(block)
        except Exception:
            temp_directory.cleanup()
            raise
        finally:
            await file.close()

        if total == 0:
            temp_directory.cleanup()
            raise HTTPException(status_code=400, detail="上传文件为空。")

        job_id = str(uuid.uuid4())
        job = TranscriptionJob(
            job_id=job_id,
            client_task_id=client_task_id,
            filename=filename,
            started_at=time.monotonic(),
            workdir=workdir,
            source=source,
            temp_directory=temp_directory,
        )
        JOBS[job_id] = job
        CLIENT_TASK_JOBS[client_task_id] = job_id
        asyncio.create_task(process_job(job))
        return {"job_id": job_id, "filename": filename}


@app.get("/api/client-tasks/{client_task_id}")
async def transcribe_status_by_client(client_task_id: str) -> dict[str, Any]:
    """Look up a job by the client-generated id.

    Lets the frontend confirm whether an upload actually registered before
    deciding to re-send the whole file after a connection drop.
    """
    remove_expired_jobs()
    job_id = CLIENT_TASK_JOBS.get(client_task_id)
    job = JOBS.get(job_id) if job_id else None
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期。")
    return job_snapshot(job)


@app.get("/api/transcribe/{job_id}")
async def transcribe_status(job_id: str) -> dict[str, Any]:
    remove_expired_jobs()
    job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期。")
    return job_snapshot(job)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "api_key_configured": str(bool(DEEPSEEK_API_KEY)).lower()}
