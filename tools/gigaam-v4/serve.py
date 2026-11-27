#!/usr/bin/env python3
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = os.environ.get("GIGAAM_HOST", "127.0.0.1")
PORT = int(os.environ.get("GIGAAM_PORT", "9876"))
MODEL_DIR = Path(os.environ.get("GIGAAM_MODEL_DIR", str(Path.home() / ".gigaam" / "GigaAM-v4")))
LOG_PATH = Path(os.environ.get("GIGAAM_LOG", str(Path.home() / ".gigaam" / "serve.log")))
MODEL_ID = "gigaam-v4-rnnt"
SAMPLE_RATE = 16_000
LONGFORM_SECONDS = 25

_lock = threading.Lock()
_model = None
_device = None
_ready = threading.Event()
_error = None


def log(message):
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(message.rstrip() + "\n")
    print(message, flush=True)


def load_model():
    global _model, _device, _error
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    import torch
    from transformers import AutoModel

    devices = ["cpu"]
    if torch.backends.mps.is_available():
        devices.insert(0, "mps")
    last_error = None
    for device in devices:
        try:
            log(f"loading {MODEL_DIR} on {device}")
            model = AutoModel.from_pretrained(
                str(MODEL_DIR),
                trust_remote_code=True,
                local_files_only=True,
                device=device,
            ).eval()
            _model = model
            _device = device
            _ready.set()
            log(f"ready on {device}")
            return
        except Exception as exc:
            last_error = exc
            log(f"load failed on {device}: {exc}")
    _error = last_error or RuntimeError("failed to load GigaAM-v4")
    log(f"fatal: {_error}")


def e2e_text(result):
    if isinstance(result, dict):
        head = result.get("e2e") or result.get("raw")
        if head is None and result:
            head = next(iter(result.values()))
        if head is None:
            return ""
        return getattr(head, "text", str(head)).strip()
    return str(result).strip()


def transcribe_file(path):
    size = path.stat().st_size
    seconds = max(0, size - 44) / (SAMPLE_RATE * 2)
    with _lock:
        if seconds > LONGFORM_SECONDS:
            result = _model.transcribe_longform(str(path))
        else:
            result = _model.transcribe(str(path))
    return e2e_text(result)


def read_part(body, boundary, name):
    marker = b"--" + boundary
    for chunk in body.split(marker):
        if b"\r\n\r\n" not in chunk:
            continue
        header, payload = chunk.split(b"\r\n\r\n", 1)
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        header_text = header.decode("utf-8", "replace")
        if f'name="{name}"' not in header_text:
            continue
        return payload
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log("%s - %s" % (self.address_string(), fmt % args))

    def _send(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?", 1)[0] not in ("/health", "/ready"):
            self._send(404, {"error": "not found"})
            return
        if _error is not None:
            self._send(500, {"model": "error", "error": str(_error)})
            return
        if not _ready.is_set():
            self._send(200, {"model": "loading"})
            return
        self._send(200, {"model": MODEL_ID, "device": _device})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/v1/audio/transcriptions":
            self._send(404, {"error": "not found"})
            return
        if _error is not None:
            self._send(500, {"error": str(_error)})
            return
        if not _ready.wait(timeout=0):
            self._send(503, {"error": "model is still loading"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        content_type = self.headers.get("Content-Type", "")
        wav = None
        if "multipart/form-data" in content_type and "boundary=" in content_type:
            boundary = content_type.split("boundary=", 1)[1].split(";", 1)[0].strip().strip('"').encode()
            wav = read_part(body, boundary, "file")
        elif body:
            wav = body
        if not wav:
            self._send(400, {"error": "missing audio file"})
            return
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
                handle.write(wav)
                temp_path = handle.name
            text = transcribe_file(Path(temp_path))
        except Exception as exc:
            log(f"transcription failed: {exc}")
            self._send(500, {"error": str(exc)})
            return
        finally:
            if temp_path:
                Path(temp_path).unlink(missing_ok=True)
        self._send(200, {"text": text})


def main():
    if not (MODEL_DIR / "model.safetensors").is_file():
        raise SystemExit(f"missing weights: {MODEL_DIR / 'model.safetensors'}")
    threading.Thread(target=load_model, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    log(f"listening on http://{HOST}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
