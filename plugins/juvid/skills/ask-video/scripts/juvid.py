#!/usr/bin/env python3
"""Command-line helper for the Juvid API (https://juvid.ai).

Standard library only, Python 3.9+. Results go to stdout as JSON; progress goes to stderr.
On an error it prints `{"error": {"status", "code", "detail"}}` to stdout and exits 1.

Environment:
  JUVID_API_KEY   required. Create one at https://juvid.ai/console/api-keys
  JUVID_API_BASE  optional. Defaults to https://juvid.ai/api

Commands:
  ask       ask questions about one or more videos (URL, local file, upload:<id>, video:<id>)
  wait      wait on a batch started with `ask --no-wait`, a bounded time per call
  text      ask questions about text, synchronously (no video)
  upload    upload a local video file and print its upload_id (ask uploads every video first)
  job       get | list | wait
  uploads   list | delete
  folders   list | create | delete
"""

from __future__ import annotations

import argparse
import http.client
import json
import mimetypes
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

VERSION = "0.1.6"
DEFAULT_BASE = "https://juvid.ai/api"
KEY_URL = "https://juvid.ai/console/api-keys"
USER_AGENT = f"juvid-claude-plugin/{VERSION}"

QUESTION_TYPES = {"noul", "choice", "score", "time"}
MAX_QUESTIONS = 64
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
TERMINAL = {"succeeded", "failed"}
CHUNK = 1024 * 1024
BATCH_DIR = Path(tempfile.gettempdir()) / "juvid-batches"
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

    def upload(self, path: Path, folder_id: str | None = None) -> dict[str, Any]:
        """Multipart upload streamed from disk. The API requires Content-Length."""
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

        url = urllib.parse.urlsplit(f"{self.base}/v1/systemone/uploads")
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
            sent, next_report = 0, 0.25
            with path.open("rb") as f:
                while chunk := f.read(CHUNK):
                    conn.send(chunk)
                    sent += len(chunk)
                    if size and sent / size >= next_report:
                        log(f"uploading {path.name}: {int(100 * sent / size)}%")
                        next_report += 0.25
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
            job = self.request("GET", f"/systemone/jobs/{urllib.parse.quote(job_id, safe='')}")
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


def video_spec(spec: str) -> tuple[str, Any]:
    """Classify a --video value. Returns (kind, value); kind 'file' carries a Path."""
    if spec.startswith(("http://", "https://")):
        return "url", spec
    if spec.startswith("upload:"):
        return "upload_id", spec[len("upload:") :]
    if spec.startswith("video:"):
        return "video_id", spec[len("video:") :]
    p = Path(spec).expanduser()
    if p.is_file():
        if p.suffix.lower() not in VIDEO_EXTS:
            raise UsageError(f"{spec}: unsupported file type (use {', '.join(sorted(VIDEO_EXTS))})")
        return "file", p
    raise UsageError(f"{spec}: not an http(s) URL, upload:<id>, video:<id> or an existing file")


def download(url: str, dest_dir: Path, *, timeout: float = 300) -> Path:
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
        got, next_report = 0, 0.25
        try:
            with dest.open("wb") as f:
                while chunk := resp.read(CHUNK):
                    f.write(chunk)
                    got += len(chunk)
                    if total and got / total >= next_report:
                        log(f"downloading {name}: {int(100 * got / total)}%")
                        next_report += 0.25
        except OSError as e:
            raise ApiError(0, "download_failed", f"{url}: {e}") from None
    if got == 0:
        raise ApiError(0, "download_failed", f"{url}: empty response")
    return dest


def submit(
    client: Client,
    videos: list[str],
    questions: dict[str, Any],
    *,
    state: str,
    model: str | None,
    callback_url: str | None,
    folder_id: str | None,
    keep_uploads: bool,
) -> list[dict[str, Any]]:
    """Upload every video first, then queue one job per video. Stops at the first quota error.

    Jobs never get a `video.url`: URLs are downloaded and uploaded like local files, so an
    unreachable link or a web page fails here, before a job is created or quota is used.
    """
    specs = [(v, *video_spec(v)) for v in videos]  # validate every input before spending quota
    entries: list[dict[str, Any]] = []
    for raw, kind, value in specs:
        entry: dict[str, Any] = {"video": raw}
        entries.append(entry)
        try:
            if kind == "url":
                with tempfile.TemporaryDirectory(prefix="juvid-") as tmp:
                    up = client.upload(download(value, Path(tmp)), folder_id)
                entry["upload_id"] = up["upload_id"]
                entry["_created_upload"] = not keep_uploads
                kind, value = "upload_id", up["upload_id"]
            elif kind == "file":
                up = client.upload(value, folder_id)
                entry["upload_id"] = up["upload_id"]
                entry["_created_upload"] = not keep_uploads
                kind, value = "upload_id", up["upload_id"]
            body: dict[str, Any] = {"state": state, "video": {kind: value}, "questions": questions}
            if model:
                body["model"] = model
            if callback_url:
                body["callback_url"] = callback_url
            accepted = client.request("POST", "/systemone/jobs", body)
            entry["job_id"] = accepted["job_id"]
            log(f"queued job {accepted['job_id']} for {raw}")
        except ApiError as e:
            entry["error"] = e.as_dict()["error"]
            if e.code == "quota_exceeded_videos":
                break  # every later video would fail the same way
    return entries


def finish(client: Client, entries: list[dict[str, Any]], videos: list[str]) -> Any:
    """Delete the temporary uploads of finished (or never queued) jobs and shape the final output."""
    for entry in entries:
        ended = entry.get("job", {}).get("status") in TERMINAL or "job_id" not in entry
        if entry.pop("_created_upload", False) and ended:
            try:
                client.request("DELETE", f"/systemone/uploads/{entry['upload_id']}")
            except ApiError as e:
                log(f"could not delete upload {entry['upload_id']}: {e}")
        entry.pop("_created_upload", None)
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


def wait_batch(client: Client, batch_id: str, wait_for: float) -> Any:
    """Poll a batch for up to `wait_for` seconds. Returns progress, or the final result once every job ended."""
    path = _batch_path(batch_id)
    if not path.is_file():
        raise UsageError(f"no batch {batch_id} on this machine (it may have finished already)")
    batch = json.loads(path.read_text(encoding="utf-8"))
    deadline = time.monotonic() + wait_for
    interval = 2.0
    while True:
        for entry in _pending(batch["entries"]):
            job = client.request("GET", f"/systemone/jobs/{urllib.parse.quote(entry['job_id'], safe='')}")
            if job["status"] in TERMINAL:
                entry["job"] = job
                log(f"job {entry['job_id']}: {job['status']}")
            else:
                entry["status"] = job["status"]
        if not _pending(batch["entries"]):
            out = finish(client, batch["entries"], batch["videos"])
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
    folder_id: str | None,
    keep_uploads: bool,
    timeout: float,
    wait: bool,
) -> Any:
    entries = submit(client, videos, questions, state=state, model=model, callback_url=callback_url,
                     folder_id=folder_id, keep_uploads=keep_uploads)
    if not wait:
        if not _pending(entries):
            return finish(client, entries, videos)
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
    return finish(client, entries, videos)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="juvid.py", description="Juvid API helper")
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("ask", help="ask questions about videos (one job per video)")
    a.add_argument("--video", action="append", required=True,
                   help="http(s) URL, local file, upload:<id> or video:<id>; repeat for several videos")
    a.add_argument("--questions", required=True, help="JSON object or path to a JSON file")
    a.add_argument("--state", default=DEFAULT_STATE, help="what the questions are about")
    a.add_argument("--model")
    a.add_argument("--callback-url")
    a.add_argument("--folder-id", help="folder for uploaded local files")
    a.add_argument("--keep-uploads", action="store_true",
                   help="keep uploaded local files (default: delete them once the job ends)")
    a.add_argument("--no-wait", action="store_true",
                   help="queue the jobs and return a batch id at once; follow with `wait <batch>`")
    a.add_argument("--timeout", type=float, default=900, help="seconds to wait per job")
    a.add_argument("--dry-run", action="store_true",
                   help="validate input and print the request bodies without calling the API")

    w = sub.add_parser("wait", help="wait on a batch from `ask --no-wait`, at most --for seconds per call")
    w.add_argument("batch")
    w.add_argument("--for", dest="wait_for", type=float, default=60,
                   help="seconds to wait in this call before printing progress (default 60)")

    t = sub.add_parser("text", help="ask questions about text (synchronous)")
    t.add_argument("--state", required=True)
    t.add_argument("--questions", required=True)
    t.add_argument("--model")

    u = sub.add_parser("upload", help="upload a local video file")
    u.add_argument("path")
    u.add_argument("--folder-id")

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
            bodies = []
            for v in args.video:
                kind, value = video_spec(v)
                video = {"upload_id": f"<upload of {value}>"} if kind in ("file", "url") else {kind: value}
                bodies.append({"state": args.state, "video": video, "questions": questions,
                               **({"model": args.model} if args.model else {})})
            return {"dry_run": True, "videos_charged": len(bodies), "requests": bodies}
        return ask(
            client_factory(), args.video, questions,
            state=args.state, model=args.model, callback_url=args.callback_url,
            folder_id=args.folder_id, keep_uploads=args.keep_uploads,
            timeout=args.timeout, wait=not args.no_wait,
        )
    client = client_factory()
    if args.cmd == "wait":
        return wait_batch(client, args.batch, args.wait_for)
    if args.cmd == "text":
        body: dict[str, Any] = {"state": args.state, "questions": load_questions(args.questions)}
        if args.model:
            body["model"] = args.model
        return client.request("POST", "/systemone", body)
    if args.cmd == "upload":
        path = Path(args.path).expanduser()
        if video_spec(str(path))[0] != "file":
            raise UsageError(f"{args.path}: not a local file")
        return client.upload(path, args.folder_id)
    if args.cmd == "job":
        if args.action == "get":
            return client.request("GET", f"/systemone/jobs/{q(args.job_id, safe='')}")
        if args.action == "wait":
            return client.wait(args.job_id, args.timeout)
        return client.request("GET", "/systemone/jobs", query={"limit": args.limit, "cursor": args.cursor})
    if args.cmd == "uploads":
        if args.action == "delete":
            client.request("DELETE", f"/systemone/uploads/{q(args.upload_id, safe='')}")
            return {"deleted": args.upload_id}
        return client.request("GET", "/systemone/uploads",
                              query={"limit": args.limit, "cursor": args.cursor, "folder_id": args.folder_id})
    if args.cmd == "folders":
        if args.action == "create":
            return client.request("POST", "/systemone/folders", {"name": args.name})
        if args.action == "delete":
            client.request("DELETE", f"/systemone/folders/{q(args.folder_id, safe='')}")
            return {"deleted": args.folder_id}
        return client.request("GET", "/systemone/folders")
    raise UsageError(f"unknown command {args.cmd}")


def _client_from_env() -> Client:
    key = os.environ.get("JUVID_API_KEY", "").strip()
    if not key:
        raise ApiError(0, "missing_api_key", f"Set JUVID_API_KEY. Create a key at {KEY_URL}")
    return Client(os.environ.get("JUVID_API_BASE", DEFAULT_BASE), key)


def _failed(out: Any) -> bool:
    if not isinstance(out, dict):
        return False
    if "results" in out:
        return not any(r.get("job", {}).get("status") == "succeeded" or
                       ("job_id" in r and "job" not in r and "error" not in r) for r in out["results"])
    if "error" in out:
        return True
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
