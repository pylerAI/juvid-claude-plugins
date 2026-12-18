#!/usr/bin/env python3
"""Command-line helper for the Juvid API (https://juvid.ai).

Standard library only, Python 3.9+. Results go to stdout as JSON; progress goes to stderr.
On an error it prints `{"error": {"status", "code", "detail"}}` to stdout and exits 1.

Environment:
  JUVID_API_KEY   required. Create one at https://juvid.ai/console/api-keys
  JUVID_API_BASE  optional. Defaults to https://juvid.ai/api

Commands:
  upload    upload local files or video URLs and print their upload ids (free)
  ask       ask questions about uploaded videos (upload:<id> or video:<id>; charged to credits)
  wait      wait on a batch started with `ask --no-wait`, a bounded time per call
  text      ask questions about text, synchronously (no video)
  live      analyze a live HLS stream; an answer every second while it runs
  job       get | list | wait
  uploads   list | delete
  folders   list | create | delete
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import http.client
import json
import mimetypes
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

VERSION = "0.1.15"
DEFAULT_BASE = "https://juvid.ai/api"
KEY_URL = "https://juvid.ai/console/api-keys"
USER_AGENT = f"juvid-claude-plugin/{VERSION}"

QUESTION_TYPES = {"noul", "choice", "score", "time"}
MAX_QUESTIONS = 16
VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}
VIDEO_TYPES = {
    "video/mp4": ".mp4",
    "video/x-m4v": ".m4v",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
}
DEFAULT_STATE = "A video submitted for review."
RETRY_STATUSES = {429, 502, 503, 504}
# Error codes after which every later request in a batch would fail the same way.
# Each pair is the current name and the one an older gateway still returns.
OUT_OF_CREDIT = {"insufficient_credits", "quota_exceeded_videos"}
UPLOAD_FULL = {"ask_upload_limit_reached", "systemone_upload_limit_reached"}
TERMINAL = {"succeeded", "failed"}
CHUNK = 1024 * 1024
# Overridable so a background upload worker shares the caller's batch directory.
BATCH_DIR = Path(os.environ.get("JUVID_BATCH_DIR") or Path(tempfile.gettempdir()) / "juvid-batches")
MB = 1024 * 1024
BATCH_ID = re.compile(r"^[0-9a-f]{12}$")


class ApiError(Exception):
    def __init__(self, status: int, code: str | None, detail: Any, **extra: Any) -> None:
        super().__init__(f"{status} {code}: {detail}")
        self.status, self.code, self.detail, self.extra = status, code, detail, extra

    def as_dict(self) -> dict[str, Any]:
        return {"error": {"status": self.status, "code": self.code, "detail": self.detail, **self.extra}}


class UsageError(ApiError):
    def __init__(self, detail: str) -> None:
        super().__init__(0, "usage_error", detail)


def _api_error(status: int, raw: bytes) -> ApiError:
    try:
        body = json.loads(raw)
    except ValueError:
        return ApiError(status, None, raw.decode("utf-8", "replace")[:500])
    if isinstance(body, dict):
        return ApiError(status, body.get("code"), body.get("detail", body))
    return ApiError(status, None, body)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class Client:
    def __init__(
        self,
        base: str,
        key: str,
        *,
        retries: int = 5,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 60,
    ) -> None:
        self.base = base.rstrip("/")
        self.key = key
        self.retries = retries
        self.sleep = sleep
        self.timeout = timeout
        # The API lives under /v1/ask; /v1/systemone is its older name. A gateway that does not
        # serve /v1/ask yet answers 403 with no error code there; then we use the old name.
        # None: not known yet.
        self.legacy: bool | None = None

    def _route(self, path: str) -> str:
        if self.legacy and path.startswith("/ask"):
            return "/systemone" + path[len("/ask") :]
        return path

    @staticmethod
    def _wrong_route(e: ApiError) -> bool:
        return e.status == 403 and not e.code

    def _resolve(self) -> None:
        """Find out which name the gateway serves, with one free GET, before a large upload."""
        if self.legacy is None:
            self.request("GET", "/ask/jobs", query={"limit": 1})

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.key}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        headers.update(extra or {})
        return headers

    def _backoff(self, attempt: int, retry_after: str | None) -> None:
        delay = float(min(2**attempt, 30))
        if retry_after and retry_after.isdigit():
            delay = float(min(int(retry_after), 60))
        log(f"retrying in {delay:.0f}s")
        self.sleep(delay)

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        query: dict[str, Any] | None = None,
    ) -> Any:
        try:
            out = self._request(method, self._route(path), body, query)
        except ApiError as e:
            if self.legacy is None and path.startswith("/ask") and self._wrong_route(e):
                log("this Juvid gateway does not serve /v1/ask yet; using /v1/systemone")
                self.legacy = True
                return self._request(method, self._route(path), body, query)
            raise
        if path.startswith("/ask") and self.legacy is None:
            self.legacy = False
        return out

    def _request(
        self,
        method: str,
        path: str,
        body: Any = None,
        query: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base}/v1{path}"
        if query:
            q = {k: v for k, v in query.items() if v is not None}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        data = None if body is None else json.dumps(body).encode()
        headers = self._headers({"Content-Type": "application/json"} if data is not None else None)
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                # 429/5xx: nothing was charged, so retrying a POST is safe.
                if e.code in RETRY_STATUSES and attempt < self.retries:
                    self._backoff(attempt, e.headers.get("Retry-After"))
                    continue
                raise _api_error(e.code, e.read()) from None
            except urllib.error.URLError as e:
                # A network error after sending a POST may have created the job; do not resend it.
                if method == "GET" and attempt < self.retries:
                    self._backoff(attempt, None)
                    continue
                raise ApiError(0, "network_error", str(e.reason)) from None
        raise AssertionError("unreachable")

    def upload(
        self,
        path: Path,
        folder_id: str | None = None,
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        """Multipart upload streamed from disk. The API requires Content-Length."""
        self._resolve()
        boundary = uuid.uuid4().hex
        name = path.name.replace('"', "%22").replace("\r", "").replace("\n", "")
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        head = b""
        if folder_id:
            head += (
                f'--{boundary}\r\nContent-Disposition: form-data; name="folder_id"\r\n\r\n'
                f"{folder_id}\r\n"
            ).encode()
        head += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        size = path.stat().st_size
        length = len(head) + size + len(tail)

        url = urllib.parse.urlsplit(f"{self.base}/v1{self._route('/ask/uploads')}")
        conn_cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(url.hostname, url.port, timeout=300)
        try:
            conn.putrequest("POST", url.path)
            for k, v in self._headers(
                {
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "Content-Length": str(length),
                }
            ).items():
                conn.putheader(k, v)
            conn.endheaders()
            conn.send(head)
            sent = 0
            with path.open("rb") as f:
                while chunk := f.read(CHUNK):
                    conn.send(chunk)
                    sent += len(chunk)
                    if progress:
                        progress(sent, size)
            conn.send(tail)
            resp = conn.getresponse()
            raw = resp.read()
        except OSError as e:
            raise ApiError(0, "network_error", str(e)) from None
        finally:
            conn.close()
        if resp.status >= 400:
            raise _api_error(resp.status, raw)
        return json.loads(raw)

    def wait(self, job_id: str, timeout: float, *, interval: float = 2.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last = None
        while True:
            job = self.request("GET", f"/ask/jobs/{urllib.parse.quote(job_id, safe='')}")
            if job["status"] != last:
                log(f"job {job_id}: {job['status']}")
                last = job["status"]
            if job["status"] in TERMINAL:
                return job
            if time.monotonic() >= deadline:
                raise ApiError(
                    0,
                    "timeout",
                    f"job still {job['status']} after {timeout:.0f}s; check later with `job get {job_id}`",
                    job_id=job_id,
                )
            self.sleep(interval)
            interval = min(interval * 1.5, 10.0)


# ---------------------------------------------------------------------------
# input helpers
# ---------------------------------------------------------------------------


def load_questions(value: str) -> dict[str, Any]:
    text = value
    if not value.lstrip().startswith("{"):
        p = Path(value).expanduser()
        if not p.is_file():
            raise UsageError("--questions must be a JSON object or a path to a JSON file")
        text = p.read_text(encoding="utf-8")
    try:
        questions = json.loads(text)
    except ValueError as e:
        raise UsageError(f"--questions is not valid JSON: {e}") from None
    if not isinstance(questions, dict) or not 0 < len(questions) <= MAX_QUESTIONS:
        raise UsageError(f"--questions must be an object of 1-{MAX_QUESTIONS} questions keyed by id")
    for qid, q in questions.items():
        if not isinstance(q, dict) or q.get("type") not in QUESTION_TYPES:
            raise UsageError(f"question {qid!r}: type must be one of {sorted(QUESTION_TYPES)}")
        if q.get("instructions") in (None, ""):
            raise UsageError(f"question {qid!r}: instructions is required")
        if q["type"] == "choice" and not (isinstance(q.get("criteria"), dict) and q["criteria"]):
            raise UsageError(f"question {qid!r}: choice needs criteria as {{option: description|null}}")
        if q["type"] == "score" and not (
            isinstance(q.get("criteria"), list) and 2 <= len(q["criteria"]) <= 10
        ):
            raise UsageError(f"question {qid!r}: score needs criteria as a list of 2-10 levels")
    return questions


def upload_source(spec: str) -> tuple[str, Any]:
    """Classify an `upload` argument. Returns ("url", str) or ("file", Path)."""
    if spec.startswith(("http://", "https://")):
        return "url", spec
    p = Path(spec).expanduser()
    if p.is_file():
        if p.suffix.lower() not in VIDEO_EXTS:
            raise UsageError(f"{spec}: unsupported file type (use {', '.join(sorted(VIDEO_EXTS))})")
        return "file", p
    raise UsageError(f"{spec}: not an http(s) URL or an existing file")


def job_video(spec: str) -> dict[str, str]:
    """Turn an `ask --video` value into the job's `video` object. Only stored videos are accepted.

    Analysis is a separate step from upload: a file or URL must go through `upload` first,
    so a failed download or upload never reaches the step that is charged.
    """
    for prefix, key in (("upload:", "upload_id"), ("video:", "video_id")):
        if spec.startswith(prefix) and spec[len(prefix) :]:
            return {key: spec[len(prefix) :]}
    if spec.startswith(("http://", "https://")) or Path(spec).expanduser().exists():
        raise UsageError(f"{spec}: upload it first with `upload {spec}`, then ask with --video upload:<upload_id>")
    raise UsageError(f"{spec}: --video takes upload:<upload_id> or video:<video_id>")


def download(
    url: str,
    dest_dir: Path,
    *,
    timeout: float = 300,
    progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Download a video URL to dest_dir so it can be uploaded. Never sends the API key.

    Fails with `download_failed` before anything is uploaded or charged when the URL
    cannot be fetched or does not return a supported video file (a web page, for example).
    """
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise ApiError(0, "download_failed", f"{url}: HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise ApiError(0, "download_failed", f"{url}: {getattr(e, 'reason', e)}") from None
    with resp:
        # get_content_type() falls back to text/plain when the header is missing.
        ctype = resp.headers.get_content_type().lower() if resp.headers.get("Content-Type") else ""
        name = Path(urllib.parse.unquote(urllib.parse.urlsplit(resp.geturl()).path)).name
        ext = Path(name).suffix.lower()
        if ext not in VIDEO_EXTS:
            ext = VIDEO_TYPES.get(ctype, "")
            name = f"{Path(name).stem or 'video'}{ext}"
        if not ext or ctype.startswith("text/"):
            raise ApiError(0, "download_failed",
                           f"{url}: not a video file (Content-Type {ctype or 'unknown'}); "
                           "use a direct link to a video file")
        dest = dest_dir / name
        total = int(resp.headers.get("Content-Length") or 0)
        got = 0
        try:
            with dest.open("wb") as f:
                while chunk := resp.read(CHUNK):
                    f.write(chunk)
                    got += len(chunk)
                    if progress:
                        progress(got, total)
        except OSError as e:
            raise ApiError(0, "download_failed", f"{url}: {e}") from None
    if got == 0:
        raise ApiError(0, "download_failed", f"{url}: empty response")
    return dest


class Progress:
    """Turn byte counts into progress: a stderr line for people, and `on_update` for `upload --no-wait`.

    On a terminal the line is redrawn in place; otherwise a line is written every few seconds.
    """

    def __init__(
        self,
        phase: str,
        video: str,
        *,
        index: int = 1,
        count: int = 1,
        on_update: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.phase, self.video, self.index, self.count = phase, video, index, count
        self.on_update, self.clock = on_update, clock
        self.tty = sys.stderr.isatty()
        self.every = 0.5 if self.tty else 5.0
        self.start = clock()
        self.last = float("-inf")

    def info(self, done: int, total: int) -> dict[str, Any]:
        elapsed = max(self.clock() - self.start, 1e-6)
        rate = done / elapsed
        out: dict[str, Any] = {"phase": self.phase, "video": self.video, "index": self.index,
                               "count": self.count, "done_mb": round(done / MB, 1),
                               "mb_per_s": round(rate / MB, 1)}
        if total:
            out["total_mb"] = round(total / MB, 1)
            out["percent"] = min(100, int(100 * done / total))
            out["eta_s"] = int((total - done) / rate) if rate > 0 else None
        return out

    @staticmethod
    def line(info: dict[str, Any]) -> str:
        name = Path(urllib.parse.urlsplit(info["video"]).path).name or info["video"]
        head = f"{info['phase']} {name}" + (f" [{info['index']}/{info['count']}]" if info["count"] > 1 else "")
        if "percent" not in info:
            return f"{head}: {info['done_mb']} MB ({info['mb_per_s']} MB/s)"
        eta = info.get("eta_s")
        left = f", ~{eta // 60}m {eta % 60:02d}s left" if eta is not None and info["percent"] < 100 else ""
        return (f"{head}: {info['percent']}% ({info['done_mb']}/{info['total_mb']} MB, "
                f"{info['mb_per_s']} MB/s{left})")

    def __call__(self, done: int, total: int) -> None:
        now = self.clock()
        finished = bool(total) and done >= total
        if not finished and now - self.last < self.every:
            return
        self.last = now
        info = self.info(done, total)
        if self.tty:
            print("\r\033[K" + self.line(info), end="\n" if finished else "", file=sys.stderr, flush=True)
        else:
            log(self.line(info))
        if self.on_update:
            self.on_update(info)


def upload_videos(
    client: Client,
    sources: list[str],
    *,
    folder_id: str | None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> Any:
    """Upload local files and video URLs, one upload per source. Uploading is free.

    URLs are downloaded without the API key and uploaded like local files, so an unreachable
    link or a web page fails here with `download_failed`. Uploads are kept until someone deletes
    them (`uploads delete`); they count against the organization's upload storage limit.
    Stops when the organization's upload storage is full: every later upload would fail the same way.
    """
    specs = [(s, *upload_source(s)) for s in sources]  # validate every input before uploading
    entries: list[dict[str, Any]] = []
    for i, (raw, kind, value) in enumerate(specs, 1):
        entry: dict[str, Any] = {"video": raw}
        entries.append(entry)

        def tracker(phase: str) -> Progress:
            return Progress(phase, raw, index=i, count=len(specs), on_update=on_progress)

        try:
            if kind == "url":
                with tempfile.TemporaryDirectory(prefix="juvid-") as tmp:
                    path = download(value, Path(tmp), progress=tracker("downloading"))
                    up = client.upload(path, folder_id, progress=tracker("uploading"))
            else:
                up = client.upload(value, folder_id, progress=tracker("uploading"))
            entry.update({"upload_id": up["upload_id"], "ref": f"upload:{up['upload_id']}",
                          "filename": up.get("filename"), "size_bytes": up.get("size_bytes")})
            log(f"uploaded {raw} as upload:{up['upload_id']}")
        except ApiError as e:
            entry["error"] = e.as_dict()["error"]
            if e.code in UPLOAD_FULL:
                break
    if len(sources) == 1:
        return entries[0]
    out: dict[str, Any] = {"uploads": entries}
    if len(entries) < len(sources):
        out["skipped"] = sources[len(entries) :]
    return out


def submit(
    client: Client,
    videos: list[str],
    questions: dict[str, Any],
    *,
    state: str,
    model: str | None,
    callback_url: str | None,
) -> list[dict[str, Any]]:
    """Queue one job per uploaded video. Stops when the credit balance runs out."""
    specs = [(v, job_video(v)) for v in videos]  # validate every input before anything is charged
    entries: list[dict[str, Any]] = []
    for raw, video in specs:
        entry: dict[str, Any] = {"video": raw}
        entries.append(entry)
        body: dict[str, Any] = {"state": state, "video": video, "questions": questions}
        if model:
            body["model"] = model
        if callback_url:
            body["callback_url"] = callback_url
        try:
            accepted = client.request("POST", "/ask/jobs", body)
            entry["job_id"] = accepted["job_id"]
            log(f"queued job {accepted['job_id']} for {raw}")
        except ApiError as e:
            entry["error"] = e.as_dict()["error"]
            if e.code in OUT_OF_CREDIT:
                break  # every later video would fail the same way
    return entries


def finish(entries: list[dict[str, Any]], videos: list[str]) -> Any:
    """Shape the final output. Uploads are left in place so they can be asked about again."""
    skipped = videos[len(entries) :]
    if len(videos) == 1:
        return entries[0]
    out: dict[str, Any] = {"results": entries}
    if skipped:
        out["skipped"] = skipped
    return out


def _pending(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in entries if "job_id" in e and "error" not in e
            and e.get("job", {}).get("status") not in TERMINAL]


def _batch_path(batch_id: str) -> Path:
    if not BATCH_ID.match(batch_id):
        raise UsageError(f"{batch_id!r} is not a batch id")
    return BATCH_DIR / f"{batch_id}.json"


def _save_batch(batch: dict[str, Any]) -> None:
    BATCH_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _batch_path(batch["batch"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(batch), encoding="utf-8")
    tmp.replace(path)


def _progress(batch: dict[str, Any]) -> dict[str, Any]:
    entries = batch["entries"]
    jobs = []
    for e in entries:
        status = "error" if "error" in e else e.get("job", {}).get("status") or e.get("status", "queued")
        jobs.append({"video": e["video"], "job_id": e.get("job_id"), "status": status})
    started = [e for e in entries if "job_id" in e and "error" not in e]
    return {
        "batch": batch["batch"],
        "status": "running",
        "done": len(started) - len(_pending(entries)),
        "total": len(started),
        "elapsed_s": int(time.time() - batch["submitted_at"]),
        "jobs": jobs,
        "next": f"wait {batch['batch']}",
    }


def start_upload(sources: list[str], *, folder_id: str | None) -> dict[str, Any]:
    """Upload in a detached worker process and return at once; follow with `wait <batch>`.

    The worker inherits the environment (the API key never goes on its command line) and
    writes its progress and final result to the batch file; `wait` only reads that file.
    """
    for s in sources:
        upload_source(s)  # fail fast on a bad path, before starting anything
    batch = {"batch": uuid.uuid4().hex[:12], "kind": "upload", "submitted_at": time.time(),
             "sources": sources, "folder_id": folder_id, "progress": None}
    _save_batch(batch)
    env = {**os.environ, "JUVID_BATCH_DIR": str(BATCH_DIR)}
    # Only the worker writes the batch file from here on (it records its own pid), so the two
    # processes never overwrite each other.
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "_upload-worker", batch["batch"]],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=env, start_new_session=True,
    )
    return _upload_progress(batch)


def upload_worker(client: Client, batch_id: str) -> Any:
    path = _batch_path(batch_id)
    batch = json.loads(path.read_text(encoding="utf-8"))
    batch["pid"] = os.getpid()
    _save_batch(batch)

    def on_progress(info: dict[str, Any]) -> None:
        batch["progress"] = info
        _save_batch(batch)

    try:
        result = upload_videos(client, batch["sources"], folder_id=batch["folder_id"], on_progress=on_progress)
    except ApiError as e:
        result = e.as_dict()
    batch["result"] = result
    _save_batch(batch)
    return result


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _upload_progress(batch: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"batch": batch["batch"], "kind": "upload", "status": "running",
                           "elapsed_s": int(time.time() - batch["submitted_at"]),
                           "progress": batch.get("progress")}
    if batch.get("progress"):
        out["line"] = Progress.line(batch["progress"])
    out["next"] = f"wait {batch['batch']}"
    return out


def _wait_upload(client: Client, path: Path, wait_for: float) -> Any:
    deadline = time.monotonic() + wait_for
    while True:
        batch = json.loads(path.read_text(encoding="utf-8"))
        if "result" in batch:
            path.unlink(missing_ok=True)
            return batch["result"]
        never_started = "pid" not in batch and time.time() - batch["submitted_at"] > 30
        if never_started or ("pid" in batch and not _alive(batch["pid"])):
            path.unlink(missing_ok=True)
            raise ApiError(0, "upload_worker_died",
                           "the background upload stopped without a result; run `upload` again")
        if time.monotonic() >= deadline:
            return _upload_progress(batch)
        client.sleep(min(1.0, max(deadline - time.monotonic(), 0.05)))


def wait_batch(client: Client, batch_id: str, wait_for: float) -> Any:
    """Poll a batch for up to `wait_for` seconds. Returns progress, or the final result once it ended."""
    path = _batch_path(batch_id)
    if not path.is_file():
        raise UsageError(f"no batch {batch_id} on this machine (it may have finished already)")
    batch = json.loads(path.read_text(encoding="utf-8"))
    if batch.get("kind") == "upload":
        return _wait_upload(client, path, wait_for)
    deadline = time.monotonic() + wait_for
    interval = 2.0
    while True:
        for entry in _pending(batch["entries"]):
            job = client.request("GET", f"/ask/jobs/{urllib.parse.quote(entry['job_id'], safe='')}")
            if job["status"] in TERMINAL:
                entry["job"] = job
                log(f"job {entry['job_id']}: {job['status']}")
            else:
                entry["status"] = job["status"]
        if not _pending(batch["entries"]):
            out = finish(batch["entries"], batch["videos"])
            path.unlink(missing_ok=True)
            return out
        _save_batch(batch)
        if time.monotonic() >= deadline:
            return _progress(batch)
        client.sleep(min(interval, max(deadline - time.monotonic(), 0.1)))
        interval = min(interval * 1.5, 10.0)


def ask(
    client: Client,
    videos: list[str],
    questions: dict[str, Any],
    *,
    state: str,
    model: str | None,
    callback_url: str | None,
    timeout: float,
    wait: bool,
) -> Any:
    entries = submit(client, videos, questions, state=state, model=model, callback_url=callback_url)
    if not wait:
        if not _pending(entries):
            return finish(entries, videos)
        batch = {"batch": uuid.uuid4().hex[:12], "submitted_at": time.time(),
                 "videos": videos, "entries": entries}
        _save_batch(batch)
        return _progress(batch)
    for entry in entries:
        if "job_id" not in entry or "error" in entry:
            continue
        try:
            entry["job"] = client.wait(entry["job_id"], timeout)
        except ApiError as e:
            entry["error"] = e.as_dict()["error"]
    return finish(entries, videos)


# ---------------------------------------------------------------------------
# Live: a live HLS stream, answered every second over one WebSocket
# ---------------------------------------------------------------------------
#
# The CLI reads the stream's HLS playlist, downloads each new segment as soon as it appears and sends it to
# `wss://.../v1/ask/live` (the same protocol the console's Live tab uses). The server cuts every segment into
# 1-second ticks and sends one `answers` message per tick. Each message from the server is printed to stdout
# as one JSON line as it arrives; the last line is a summary.

LIVE_PATH = "/v1/ask/live"
LIVE_READY_TIMEOUT_S = 30.0
# After `stop` the server finishes the analysis and keeping the clips (up to about a minute), then sends `closed`.
LIVE_CLOSE_TIMEOUT_S = 75.0
# The server refuses a clip longer than this (seconds).
LIVE_MAX_SEGMENT_S = 12.0
LIVE_MAX_CLIP_BYTES = 16 * 1024 * 1024
LIVE_DEFAULT_HEIGHT = 480
# Close codes the gateway uses, as error codes.
LIVE_CLOSE_CODES = {
    4400: (400, "bad_request"),
    4401: (401, "unauthorized"),
    4402: (402, "insufficient_credits"),
    4403: (403, "forbidden"),
    4404: (404, "live_disabled"),
    4409: (409, "session_limit"),
    4451: (451, "unavailable_in_region"),
    4503: (503, "unavailable"),
}
LIVE_PRINTED = {"status", "answers", "clip_failed", "archive_failed", "error", "closed"}


class WebSocketClosed(Exception):
    def __init__(self, code: int | None, reason: str) -> None:
        super().__init__(f"{code} {reason}")
        self.code, self.reason = code, reason


class WebSocket:
    """A minimal RFC 6455 client: text and binary messages, ping/pong, close. Sends are thread-safe;
    one thread reads."""

    def __init__(self, sock: socket.socket, rest: bytes = b"") -> None:
        self.sock = sock
        self.buf = rest
        self.lock = threading.Lock()
        self.closed = False

    @classmethod
    def connect(cls, url: str, headers: dict[str, str], timeout: float = 30) -> WebSocket:
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("ws", "wss") or not u.hostname:
            raise UsageError(f"not a WebSocket URL: {url}")
        port = u.port or (443 if u.scheme == "wss" else 80)
        try:
            sock = socket.create_connection((u.hostname, port), timeout=timeout)
            if u.scheme == "wss":
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
        except OSError as e:
            raise ApiError(0, "network_error", str(e)) from None
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        host = u.hostname if u.port is None else f"{u.hostname}:{u.port}"
        lines = [f"GET {path} HTTP/1.1", f"Host: {host}", "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = sock.recv(4096)
            if not chunk:
                raise ApiError(0, "network_error", "the server closed the connection during the handshake")
            raw += chunk
            if len(raw) > 65536:
                raise ApiError(0, "network_error", "handshake response too large")
        head, rest = raw.split(b"\r\n\r\n", 1)
        status_line, *header_lines = head.decode("latin-1").split("\r\n")
        parts = status_line.split(" ", 2)
        status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        if status != 101:
            sock.close()
            raise _api_error(status, rest[:2000])
        got = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in header_lines)}
        want = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        if got.get("sec-websocket-accept") != want:
            sock.close()
            raise ApiError(0, "network_error", "bad WebSocket handshake")
        sock.settimeout(None)
        return cls(sock, rest)

    @staticmethod
    def frame(opcode: int, payload: bytes, mask: bool = True) -> bytes:
        head = bytes([0x80 | opcode])
        n = len(payload)
        bit = 0x80 if mask else 0
        if n < 126:
            head += bytes([bit | n])
        elif n < 65536:
            head += bytes([bit | 126]) + struct.pack("!H", n)
        else:
            head += bytes([bit | 127]) + struct.pack("!Q", n)
        if not mask:
            return head + payload
        key = os.urandom(4)
        return head + key + _xor(payload, key)

    def _send(self, opcode: int, payload: bytes) -> None:
        with self.lock:
            if self.closed:
                raise WebSocketClosed(None, "closed")
            self.sock.sendall(self.frame(opcode, payload))

    def send_text(self, text: str) -> None:
        self._send(0x1, text.encode())

    def send_json(self, obj: Any) -> None:
        self.send_text(json.dumps(obj))

    def send_binary(self, data: bytes) -> None:
        self._send(0x2, data)

    def send_message_pair(self, obj: Any, data: bytes) -> None:
        """A JSON message and the binary message that belongs to it, with nothing sent between them."""
        with self.lock:
            if self.closed:
                raise WebSocketClosed(None, "closed")
            self.sock.sendall(self.frame(0x1, json.dumps(obj).encode()) + self.frame(0x2, data))

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self.buf)))
            if not chunk:
                raise WebSocketClosed(1006, "connection lost")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self) -> str | bytes:
        """The next text (str) or binary (bytes) message. Raises WebSocketClosed on close."""
        parts: list[bytes] = []
        kind = None
        while True:
            b0, b1 = self._read(2)
            opcode, fin = b0 & 0x0F, b0 & 0x80
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack("!H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._read(8))[0]
            key = self._read(4) if b1 & 0x80 else None
            payload = self._read(n)
            if key:
                payload = _xor(payload, key)
            if opcode == 0x8:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else None
                with contextlib.suppress(OSError, WebSocketClosed):
                    self._send(0x8, payload[:2])
                self.closed = True
                raise WebSocketClosed(code, payload[2:].decode("utf-8", "replace"))
            if opcode == 0x9:
                with contextlib.suppress(OSError, WebSocketClosed):
                    self._send(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                kind = opcode
            parts.append(payload)
            if fin:
                data = b"".join(parts)
                return data.decode() if kind == 0x1 else data

    def close(self, code: int = 1000) -> None:
        with contextlib.suppress(OSError, WebSocketClosed):
            self._send(0x8, struct.pack("!H", code))
        self.closed = True
        with contextlib.suppress(OSError):
            self.sock.close()


def _xor(data: bytes, key: bytes) -> bytes:
    n = len(data)
    mask = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(mask, "big")).to_bytes(n, "big")


def live_url(base: str) -> str:
    u = urllib.parse.urlsplit(base.rstrip("/"))
    scheme = {"https": "wss", "http": "ws"}.get(u.scheme, u.scheme)
    return urllib.parse.urlunsplit((scheme, u.netloc, u.path + LIVE_PATH, "", ""))


# --- HLS -----------------------------------------------------------------------------------------


def _attrs(line: str) -> dict[str, str]:
    return {k.upper(): v.strip('"') for k, v in re.findall(r'([A-Za-z0-9-]+)=("[^"]*"|[^,]*)', line.split(":", 1)[-1])}


def pick_variant(text: str, base: str, max_height: int) -> str | None:
    """The master playlist's variant with the largest height at or under max_height (the console's rule):
    the first variant when none has a height, the lowest when all are taller."""
    lines = [ln.strip() for ln in text.splitlines()]
    variants = []
    for i, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF:"):
            continue
        uri = next((x for x in lines[i + 1:] if x and not x.startswith("#")), None)
        if uri is None:
            continue
        a = _attrs(ln)
        m = re.match(r"\d+x(\d+)", a.get("RESOLUTION", ""))
        bw = a.get("BANDWIDTH", "0")
        variants.append((urllib.parse.urljoin(base, uri), int(m.group(1)) if m else None,
                         int(bw) if bw.isdigit() else 0))
    if not variants:
        return None
    sized = [v for v in variants if v[1] is not None]
    if not sized:
        return variants[0][0]
    fit = [v for v in sized if v[1] <= max_height]
    if fit:
        return max(fit, key=lambda v: (v[1], v[2]))[0]
    return min(sized, key=lambda v: (v[1], v[2]))[0]


def parse_media_playlist(text: str, base: str) -> dict[str, Any]:
    seq = 0
    target = 2.0
    segments: list[dict[str, Any]] = []
    encrypted = ended = False
    duration: float | None = None
    discontinuity = False
    init: str | None = None
    for raw in text.splitlines():
        ln = raw.strip()
        if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(ln.split(":", 1)[1])
        elif ln.startswith("#EXT-X-TARGETDURATION:"):
            target = float(ln.split(":", 1)[1])
        elif ln.startswith("#EXT-X-KEY:"):
            encrypted = _attrs(ln).get("METHOD", "NONE").upper() != "NONE"
        elif ln.startswith("#EXT-X-MAP:"):
            uri = _attrs(ln).get("URI")
            init = urllib.parse.urljoin(base, uri) if uri else None
        elif ln.startswith("#EXT-X-DISCONTINUITY") and not ln.startswith("#EXT-X-DISCONTINUITY-"):
            discontinuity = True
        elif ln.startswith("#EXT-X-ENDLIST"):
            ended = True
        elif ln.startswith("#EXTINF:"):
            duration = float(ln.split(":", 1)[1].split(",", 1)[0])
        elif ln and not ln.startswith("#") and duration is not None:
            segments.append({"seq": seq + len(segments), "url": urllib.parse.urljoin(base, ln),
                             "duration": duration, "discontinuity": discontinuity, "map": init})
            duration, discontinuity = None, False
    return {"target": target, "segments": segments, "encrypted": encrypted, "ended": ended}


def _fetch(url: str, timeout: float = 15) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(LIVE_MAX_CLIP_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, "source_unreadable", f"the stream answered HTTP {e.code} ({urllib.parse.urlsplit(url).netloc})") from None
    except (urllib.error.URLError, OSError) as e:
        raise ApiError(0, "source_unreadable", f"could not read the stream ({urllib.parse.urlsplit(url).netloc}): {getattr(e, 'reason', e)}") from None


class HlsSegments:
    """Yields each new segment of a live HLS stream once, as one clip file (fMP4: init + segment; MPEG-TS:
    the segment), starting at the live edge."""

    def __init__(self, url: str, max_height: int, fetch: Callable[[str], bytes] = _fetch,
                 clock: Callable[[], float] = time.time) -> None:
        self.fetch, self.clock = fetch, clock
        text = fetch(url).decode("utf-8", "replace")
        if "#EXTM3U" not in text:
            raise ApiError(0, "source_unreadable", "the link is not an HLS playlist (.m3u8)")
        if re.search(r"^#EXTINF:", text, re.M):
            self.url = url
        else:
            chosen = pick_variant(text, url, max_height)
            if chosen is None:
                raise ApiError(0, "source_unreadable", "the playlist lists no streams")
            self.url = chosen
        self.last_seq: int | None = None
        self.inits: dict[str, bytes] = {}
        self.cursor_ms: float | None = None
        self.ended = False

    def poll(self) -> tuple[list[dict[str, Any]], float]:
        """New segments since the last poll, and how long to wait before polling again (seconds)."""
        pl = parse_media_playlist(self.fetch(self.url).decode("utf-8", "replace"), self.url)
        if pl["encrypted"]:
            raise ApiError(0, "source_encrypted", "the stream is encrypted (EXT-X-KEY); it cannot be analyzed")
        segs = pl["segments"]
        if self.last_seq is None and segs:
            segs = segs[-1:]  # start at the live edge
        new = [s for s in segs if self.last_seq is None or s["seq"] > self.last_seq]
        out = []
        for s in new:
            if s["duration"] > LIVE_MAX_SEGMENT_S:
                raise ApiError(0, "segment_too_long",
                               f"the stream's segments are {s['duration']:.0f} s; at most {LIVE_MAX_SEGMENT_S:.0f} s are supported")
            body = self.fetch(s["url"])
            init = b""
            if s["map"]:
                if s["map"] not in self.inits:
                    self.inits[s["map"]] = self.fetch(s["map"])
                init = self.inits[s["map"]]
            # Broadcast time of the clip: a segment ends when it first shows up in the playlist; the next ones
            # follow on by their durations so clips neither overlap nor leave gaps (the console's rule).
            now_ms = self.clock() * 1000
            if self.cursor_ms is None or s["discontinuity"] or self.cursor_ms > now_ms + 30_000:
                self.cursor_ms = now_ms - s["duration"] * 1000
            start = self.cursor_ms
            self.cursor_ms = start + s["duration"] * 1000
            self.last_seq = s["seq"]
            data = init + body
            if len(data) > LIVE_MAX_CLIP_BYTES:
                raise ApiError(0, "segment_too_large", "a segment is larger than 16 MB; pick a lower --max-height")
            out.append({"data": data, "start_ms": int(start), "end_ms": int(self.cursor_ms),
                        "mime_type": "video/mp4" if s["map"] else "video/mp2t"})
        self.ended = pl["ended"]
        return out, max(0.5, pl["target"] / 2)


# --- session -------------------------------------------------------------------------------------


def _emit(msg: dict[str, Any]) -> None:
    print(json.dumps(msg, ensure_ascii=False), flush=True)


def live(
    base: str,
    key: str,
    source: str,
    questions: dict[str, Any],
    *,
    state: str,
    max_height: int = LIVE_DEFAULT_HEIGHT,
    duration: float | None = None,
    connect: Callable[..., WebSocket] = WebSocket.connect,
    segments: Callable[[str, int], HlsSegments] = HlsSegments,
    emit: Callable[[dict[str, Any]], None] = _emit,
) -> dict[str, Any]:
    """Analyze a live HLS stream until `duration` seconds pass, the stream ends, Ctrl-C, or the server stops."""
    hls = segments(source, max_height)
    ws = connect(live_url(base), {"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT})
    # Only the host: stream links often carry an access token in the path or the query.
    summary: dict[str, Any] = {"source": urllib.parse.urlsplit(hls.url).netloc, "clips_sent": 0, "answers": 0}
    ready = threading.Event()
    done = threading.Event()
    stop_sending = threading.Event()
    result: dict[str, Any] = {}

    def reader() -> None:
        try:
            while True:
                raw = ws.recv()
                if not isinstance(raw, str):
                    continue
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind == "ready":
                    summary["session_id"] = msg.get("session_id")
                    ready.set()
                    continue
                if kind == "answers":
                    summary["answers"] += 1
                if kind in LIVE_PRINTED:
                    emit(msg)
                if kind == "error" and msg.get("fatal"):
                    summary["error"] = msg.get("code")
                    stop_sending.set()
                if kind == "closed":
                    summary["closed"] = {k: v for k, v in msg.items() if k != "type"}
                    stop_sending.set()
                    break
        except WebSocketClosed as e:
            if "closed" not in summary:
                result["close"] = (e.code, e.reason)
        except (OSError, ValueError) as e:
            result["close"] = (1006, str(e))
        finally:
            stop_sending.set()
            ready.set()
            done.set()

    ws.send_json({"type": "start", "state": state, "questions": questions})
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    log(f"live: connecting ({summary['source']})")
    ready.wait(LIVE_READY_TIMEOUT_S)
    if "close" in result:
        ws.close()
        code, reason = result["close"]
        status, err = LIVE_CLOSE_CODES.get(code or 0, (0, "closed"))
        raise ApiError(status, err, reason or f"the server closed the connection ({code})")
    if not ready.is_set():
        ws.close()
        raise ApiError(0, "timeout", "the server did not accept the session")
    log(f"live: session {summary.get('session_id')} started; Ctrl-C to stop")
    started = time.monotonic()
    index = 0
    stopped_by = "server"
    try:
        while not stop_sending.is_set():
            if duration is not None and time.monotonic() - started >= duration:
                stopped_by = "duration"
                break
            clips, wait = hls.poll()
            for c in clips:
                if stop_sending.is_set():
                    break
                ws.send_message_pair({"type": "clip", "index": index, "media_start_ms": c["start_ms"],
                                      "media_end_ms": c["end_ms"], "mime_type": c["mime_type"]}, c["data"])
                index += 1
                summary["clips_sent"] = index
            if hls.ended:
                stopped_by = "stream_ended"
                break
            stop_sending.wait(wait)
    except KeyboardInterrupt:
        stopped_by = "interrupted"
    except ApiError as e:
        summary["source_error"] = e.as_dict()["error"]
        stopped_by = "source_error"
    except WebSocketClosed:
        pass
    summary["stopped_by"] = stopped_by
    if not done.is_set():
        log("live: stopping; waiting for the last answers and for the clips to be kept")
        with contextlib.suppress(OSError, WebSocketClosed):
            ws.send_json({"type": "stop"})
        done.wait(LIVE_CLOSE_TIMEOUT_S)
    ws.close()
    if "close" in result and "closed" not in summary:
        code, reason = result["close"]
        status, err = LIVE_CLOSE_CODES.get(code or 0, (0, "closed"))
        summary["error"] = summary.get("error") or err
        summary["close"] = {"code": code, "reason": reason, "status": status}
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="juvid.py", description="Juvid API helper")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    u = sub.add_parser("upload", help="upload local files or video URLs (free); prints upload ids for ask")
    u.add_argument("video", nargs="+", help="local video file or http(s) URL of a video file")
    u.add_argument("--folder-id")
    u.add_argument("--no-wait", action="store_true",
                   help="upload in the background and return a batch id at once; follow with `wait <batch>`")

    uw = sub.add_parser("_upload-worker")  # internal: the background half of `upload --no-wait`
    uw.add_argument("batch")

    a = sub.add_parser("ask", help="ask questions about uploaded videos (one job each, charged to credits by input tokens)")
    a.add_argument("--video", action="append", required=True,
                   help="upload:<upload_id> or video:<video_id>; repeat for several videos")
    a.add_argument("--questions", required=True, help="JSON object or path to a JSON file")
    a.add_argument("--state", default=DEFAULT_STATE, help="what the questions are about")
    a.add_argument("--model")
    a.add_argument("--callback-url")
    a.add_argument("--no-wait", action="store_true",
                   help="queue the jobs and return a batch id at once; follow with `wait <batch>`")
    a.add_argument("--timeout", type=float, default=900, help="seconds to wait per job")
    a.add_argument("--dry-run", action="store_true",
                   help="validate input and print the request bodies without calling the API")

    w = sub.add_parser("wait", help="wait on a batch from `upload --no-wait` or `ask --no-wait`, "
                                    "at most --for seconds per call")
    w.add_argument("batch")
    w.add_argument("--for", dest="wait_for", type=float, default=60,
                   help="seconds to wait in this call before printing progress (default 60)")

    lv = sub.add_parser("live", help="analyze a live HLS stream, an answer every second (stdout: one JSON line "
                                     "per server message, then a summary)")
    lv.add_argument("source", help="the stream's HLS playlist URL (.m3u8)")
    lv.add_argument("--questions", required=True, help="JSON object or path to a JSON file")
    lv.add_argument("--state", default="A live stream.", help="what the questions are about")
    lv.add_argument("--max-height", type=int, default=LIVE_DEFAULT_HEIGHT,
                    help="pick the stream's rendition at or under this height (default 480)")
    lv.add_argument("--duration", type=float, help="stop after this many seconds (default: until Ctrl-C or the stream ends)")

    t = sub.add_parser("text", help="ask questions about text (synchronous)")
    t.add_argument("--state", required=True)
    t.add_argument("--questions", required=True)
    t.add_argument("--model")

    j = sub.add_parser("job").add_subparsers(dest="action", required=True)
    jg = j.add_parser("get")
    jg.add_argument("job_id")
    jw = j.add_parser("wait")
    jw.add_argument("job_id")
    jw.add_argument("--timeout", type=float, default=900)
    jl = j.add_parser("list")
    jl.add_argument("--limit", type=int, default=20)
    jl.add_argument("--cursor")

    up = sub.add_parser("uploads").add_subparsers(dest="action", required=True)
    ul = up.add_parser("list")
    ul.add_argument("--limit", type=int, default=20)
    ul.add_argument("--cursor")
    ul.add_argument("--folder-id")
    ud = up.add_parser("delete")
    ud.add_argument("upload_id")

    f = sub.add_parser("folders").add_subparsers(dest="action", required=True)
    f.add_parser("list")
    fc = f.add_parser("create")
    fc.add_argument("name")
    fd = f.add_parser("delete")
    fd.add_argument("folder_id")
    return p


def run(args: argparse.Namespace, client_factory: Callable[[], Client]) -> Any:
    q = urllib.parse.quote
    if args.cmd == "ask":
        questions = load_questions(args.questions)
        if args.dry_run:
            bodies = [{"state": args.state, "video": job_video(v), "questions": questions,
                       **({"model": args.model} if args.model else {})} for v in args.video]
            return {"dry_run": True, "requests_charged": len(bodies), "requests": bodies}
        return ask(
            client_factory(), args.video, questions,
            state=args.state, model=args.model, callback_url=args.callback_url,
            timeout=args.timeout, wait=not args.no_wait,
        )
    client = client_factory()
    if args.cmd == "live":
        return live(client.base, client.key, args.source, load_questions(args.questions),
                    state=args.state, max_height=args.max_height, duration=args.duration)
    if args.cmd == "wait":
        return wait_batch(client, args.batch, args.wait_for)
    if args.cmd == "text":
        body: dict[str, Any] = {"state": args.state, "questions": load_questions(args.questions)}
        if args.model:
            body["model"] = args.model
        return client.request("POST", "/ask", body)
    if args.cmd == "upload":
        if args.no_wait:
            return start_upload(args.video, folder_id=args.folder_id)
        return upload_videos(client, args.video, folder_id=args.folder_id)
    if args.cmd == "_upload-worker":
        return upload_worker(client, args.batch)
    if args.cmd == "job":
        if args.action == "get":
            return client.request("GET", f"/ask/jobs/{q(args.job_id, safe='')}")
        if args.action == "wait":
            return client.wait(args.job_id, args.timeout)
        return client.request("GET", "/ask/jobs", query={"limit": args.limit, "cursor": args.cursor})
    if args.cmd == "uploads":
        if args.action == "delete":
            client.request("DELETE", f"/ask/uploads/{q(args.upload_id, safe='')}")
            return {"deleted": args.upload_id}
        return client.request("GET", "/ask/uploads",
                              query={"limit": args.limit, "cursor": args.cursor, "folder_id": args.folder_id})
    if args.cmd == "folders":
        if args.action == "create":
            return client.request("POST", "/ask/folders", {"name": args.name})
        if args.action == "delete":
            client.request("DELETE", f"/ask/folders/{q(args.folder_id, safe='')}")
            return {"deleted": args.folder_id}
        return client.request("GET", "/ask/folders")
    raise UsageError(f"unknown command {args.cmd}")


def _client_from_env() -> Client:
    key = os.environ.get("JUVID_API_KEY", "").strip()
    if not key:
        raise ApiError(0, "missing_api_key", f"Set JUVID_API_KEY. Create a key at {KEY_URL}")
    return Client(os.environ.get("JUVID_API_BASE", DEFAULT_BASE), key)


def _failed(out: Any) -> bool:
    if not isinstance(out, dict):
        return False
    if "uploads" in out:
        return not any("upload_id" in u for u in out["uploads"])
    if "results" in out:
        return not any(r.get("job", {}).get("status") == "succeeded" or
                       ("job_id" in r and "job" not in r and "error" not in r) for r in out["results"])
    if "error" in out:
        return True
    if "clips_sent" in out:  # live
        return bool(out.get("source_error")) or out.get("answers", 0) == 0
    return out.get("job", out).get("status") == "failed"


def main(argv: list[str] | None = None, client_factory: Callable[[], Client] = _client_from_env) -> int:
    args = build_parser().parse_args(argv)
    try:
        out = run(args, client_factory)
    except ApiError as e:
        print(json.dumps(e.as_dict(), indent=2, ensure_ascii=False))
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 1 if _failed(out) else 0


if __name__ == "__main__":
    sys.exit(main())
