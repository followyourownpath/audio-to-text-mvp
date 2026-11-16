# Audio to Text MVP

A local, mobile-friendly web app for importing iPhone voice recordings and transcribing them with DeepSeek ASR.

## Requirements

- macOS (or another OS that can run Python and FFmpeg)
- Python 3.10+
- FFmpeg
- A DeepSeek API key with available balance/quota

## Run locally on a Mac

```bash
# 1. Install FFmpeg if needed
brew install ffmpeg

# 2. Enter this project folder and create a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 3. Install dependencies
python -m pip install -r requirements.txt

# 4. Configure the API key
cp .env.example .env
# Edit .env and replace the placeholder with your real key

# 5. Start the app
uvicorn app:app --host 0.0.0.0 --port 8000 --reload
```

Open <http://127.0.0.1:8000> on the Mac. To use it from an iPhone on the same Wi-Fi, run `ipconfig getifaddr en0` on the Mac and open `http://MAC_LAN_IP:8000` on the iPhone. Keep the Mac and app running. This LAN mode is for a trusted home network only; the development server has no login/authentication, so do not expose it directly to the public internet. For Mac-only access, you can bind to `127.0.0.1` instead.

## What it does

1. Accepts an audio file from the browser.
2. Saves it in a temporary directory.
3. Uses FFmpeg to convert/downmix to 16 kHz, mono, 16-bit PCM WAV.
4. Splits the recording into 110-second WAV chunks (below DeepSeek's 120-second limit and comfortably below the 8 MiB limit for this encoding).
5. Sends chunks sequentially to `POST https://api.deepseek.com/v1/tools/asr`.
6. Shows status and progress while processing, and adds each successful chunk to the transcript immediately.
7. Retries a failed chunk without resending chunks that already succeeded. Temporary transport errors and HTTP 408/409/425/429/5xx responses are retried up to five attempts total for that chunk; other HTTP errors stop the task immediately.
8. Stops after five consecutive failed attempts for one chunk, keeps completed transcript text, and reports success/failure counts, retry count, and elapsed time.
9. Deletes the original audio and temporary chunks when the job ends. The in-memory transcript remains available to the page for up to one hour.

## Current limitations

- Job state is held in the running FastAPI process. Refreshing the page, restarting the server, or opening the app in a different browser does not restore the job automatically.
- If the page loses its connection while the server is still running, it keeps polling the same job. If the server itself stops, its in-memory job state is lost.
- A timeout or dropped response can happen after DeepSeek has processed a chunk. Retrying that chunk may therefore create duplicate usage for that one chunk; previously successful chunks are not resent.
- Chunk boundaries can split a word or sentence. The transcript is concatenated in order, but boundary punctuation may need manual editing.
- No speaker diarization is performed.
- No transcript history or database is included.
- The app is intended for local personal testing. It has no authentication, so do not expose it to the public internet.

## Privacy and consent

The original recording and temporary WAV chunks are deleted when processing ends, including after errors. The audio is transmitted to DeepSeek for recognition. Only upload recordings you have permission to process, and tell other participants when appropriate. Avoid uploading sensitive conversations unless you are comfortable with the provider's processing terms.

## API details

DeepSeek ASR expects `multipart/form-data` with a `file` field containing 16-bit PCM WAV or Ogg Opus. Current official limits documented by DeepSeek: 8 MiB maximum file size and 120 seconds maximum duration per request. This project uses 110-second mono WAV chunks at 16 kHz. Official docs: <https://api-docs.deepseek.com/zh-cn/guides/asr/>
