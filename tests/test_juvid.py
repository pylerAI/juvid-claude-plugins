"""Tests for juvid.py against an in-process fake API. Standard library only.

Run: python3 -m unittest discover -s tests
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins/juvid/skills/ask-video/scripts"))

import juvid  # noqa: E402

KEY = "jv_live_test"
MEDIA = b"\x00\x00\x00\x18ftypmp42fake-video"
QUESTIONS = json.dumps(
    {
        "violence": {"type": "noul", "instructions": "Is there violence?"},
        "when": {"type": "time", "instructions": "When does a person appear?"},
    }
)
RESULT = {
    "id": "r1",
    "model": "m",
    "answers": {
        "violence": {"type": "noul", "noul": 0.04},
        "when": {"type": "time", "presence": 0.9, "best": {"start": 1, "end": 3, "score": 0.9},
                 "segments": [{"start": 1, "end": 3, "score": 0.9}]},
    },
}


class FakeApi:
    """Scriptable fake of the Juvid API. `script` maps (method, path) to a list of responses."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.script: dict[tuple[str, str], list[tuple[int, object]]] = {}
        self.polls_before_done = 1
        self.jobs: dict[str, int] = {}
        # Files served under /media/ (a third-party host, not the API): path -> (status, content type, bytes).
        self.media: dict[str, tuple[int, str, bytes]] = {}
        self.downloads: list[dict] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence
                pass

            def _media(self) -> None:
                api.downloads.append({"path": self.path, "headers": dict(self.headers)})
                status, ctype, raw = api.media.get(self.path, (200, "video/mp4", MEDIA))
                self.send_response(status)
                if ctype:
                    self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self, method: str) -> None:
                if method == "GET" and self.path.startswith("/media/"):
                    return self._media()
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                api.calls.append({"method": method, "path": self.path, "headers": dict(self.headers),
                                  "body": body, "length": length})
                # A scripted response may carry a third element: extra response headers.
                status, payload, *extra = api.respond(method, self.path, self.headers, body)
                raw = b"" if payload is None else json.dumps(payload).encode()
                self.send_response(status)
                for name, value in (extra[0] if extra else {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_DELETE(self):
                self._handle("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.base = f"{self.origin}/api"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def respond(self, method, path, headers, body):
        if headers.get("Authorization") != f"Bearer {KEY}":
            return 401, {"detail": "bad key", "code": "unauthorized"}
        path = path.split("?")[0]
        queued = self.script.get((method, path))
        if queued:
            return queued.pop(0)
        if method == "POST" and path == "/api/v1/systemone":
            return 200, RESULT
        if method == "POST" and path == "/api/v1/systemone/jobs":
            job_id = f"job{len(self.jobs) + 1}"
            self.jobs[job_id] = 0
            return 202, {"job_id": job_id, "status": "queued"}
        if method == "GET" and path.startswith("/api/v1/systemone/jobs/"):
            job_id = path.rsplit("/", 1)[1]
            self.jobs[job_id] += 1
            done = self.jobs[job_id] > self.polls_before_done
            return 200, {"job_id": job_id, "status": "succeeded" if done else "processing", "model": "m",
                         "result": RESULT if done else None, "error": None,
                         "created_at": "2026-11-27T00:00:00Z", "updated_at": "2026-11-27T00:00:01Z"}
        if method == "POST" and path == "/api/v1/systemone/uploads":
            return 201, {"upload_id": "up1", "filename": "clip.mp4", "size_bytes": 4,
                         "content_type": "video/mp4", "created_at": "2026-11-27T00:00:00Z"}
        if method == "DELETE" and path.startswith("/api/v1/systemone/uploads/"):
            return 204, None
        return 404, {"detail": "not found", "code": None}


class JuvidCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FakeApi()
        self.addCleanup(self.api.close)
        self.sleeps: list[float] = []

    def client(self) -> juvid.Client:
        return juvid.Client(self.api.base, KEY, sleep=self.sleeps.append)

    def run_cli(self, *argv: str) -> tuple[int, object]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = juvid.main(list(argv), client_factory=self.client)
        return code, json.loads(out.getvalue())

    def url(self, name: str) -> str:
        return f"{self.api.origin}/media/{name}"

    def posts(self, path: str) -> list[dict]:
        return [c for c in self.api.calls if c["method"] == "POST" and c["path"].endswith(path)]

    def test_ask_url_downloads_uploads_then_queues(self):
        code, out = self.run_cli("ask", "--video", self.url("a.mp4"), "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(out["job"]["status"], "succeeded")
        self.assertEqual(out["job"]["result"]["answers"]["violence"]["noul"], 0.04)
        self.assertEqual(out["upload_id"], "up1")
        # The URL is fetched without the API key, then uploaded; the job never gets `video.url`.
        self.assertEqual(len(self.api.downloads), 1)
        self.assertNotIn("Authorization", self.api.downloads[0]["headers"])
        upload = self.posts("/systemone/uploads")[0]
        self.assertIn(MEDIA, upload["body"])
        self.assertIn(b'filename="a.mp4"', upload["body"])
        body = json.loads(self.posts("/systemone/jobs")[0]["body"])
        self.assertEqual(body["video"], {"upload_id": "up1"})
        self.assertNotIn("model", body)
        deletes = [c["path"] for c in self.api.calls if c["method"] == "DELETE"]
        self.assertEqual(deletes, ["/api/v1/systemone/uploads/up1"])

    def test_url_without_extension_named_from_content_type(self):
        self.api.media["/media/stream"] = (200, "video/webm", MEDIA)
        code, _ = self.run_cli("ask", "--video", self.url("stream"), "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertIn(b'filename="stream.webm"', self.posts("/systemone/uploads")[0]["body"])

    def test_url_web_page_fails_before_upload_or_job(self):
        self.api.media["/media/watch.mp4"] = (200, "text/html; charset=utf-8", b"<html></html>")
        code, out = self.run_cli("ask", "--video", self.url("watch.mp4"), "--questions", QUESTIONS)
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "download_failed")
        self.assertEqual(self.api.calls, [])  # nothing uploaded, nothing charged

    def test_url_unknown_type_fails(self):
        self.api.media["/media/blob"] = (200, "", MEDIA)
        code, out = self.run_cli("ask", "--video", self.url("blob"), "--questions", QUESTIONS)
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "download_failed")
        self.assertEqual(self.api.calls, [])

    def test_url_http_error_fails_and_batch_continues(self):
        self.api.media["/media/gone.mp4"] = (404, "text/plain", b"nope")
        code, out = self.run_cli("ask", "--questions", QUESTIONS,
                                 "--video", self.url("gone.mp4"), "--video", self.url("ok.mp4"))
        self.assertEqual(code, 0)
        self.assertEqual(out["results"][0]["error"]["code"], "download_failed")
        self.assertIn("404", out["results"][0]["error"]["detail"])
        self.assertEqual(out["results"][1]["job"]["status"], "succeeded")
        self.assertEqual(len(self.posts("/systemone/jobs")), 1)

    def test_ask_local_file_uploads_then_deletes(self):
        with tempfile.TemporaryDirectory() as d:
            clip = Path(d) / 'clip "1".mp4'
            clip.write_bytes(b"\x00\x01\x02\x03")
            code, out = self.run_cli("ask", "--video", str(clip), "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        upload = self.posts("/systemone/uploads")[0]
        self.assertEqual(upload["length"], len(upload["body"]))  # Content-Length is exact
        self.assertIn(b"\x00\x01\x02\x03", upload["body"])
        self.assertIn(b'filename="clip %221%22.mp4"', upload["body"])
        job_body = json.loads(self.posts("/systemone/jobs")[0]["body"])
        self.assertEqual(job_body["video"], {"upload_id": "up1"})
        deletes = [c for c in self.api.calls if c["method"] == "DELETE"]
        self.assertEqual([c["path"] for c in deletes], ["/api/v1/systemone/uploads/up1"])

    def test_keep_uploads(self):
        with tempfile.TemporaryDirectory() as d:
            clip = Path(d) / "clip.mp4"
            clip.write_bytes(b"x")
            self.run_cli("ask", "--video", str(clip), "--questions", QUESTIONS, "--keep-uploads")
        self.assertFalse([c for c in self.api.calls if c["method"] == "DELETE"])

    def test_retries_503_then_succeeds(self):
        self.api.script[("POST", "/api/v1/systemone/jobs")] = [(503, {"detail": "busy", "code": "systemone_unavailable"})]
        code, out = self.run_cli("ask", "--video", self.url("a.mp4"), "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.posts("/systemone/jobs")), 2)
        self.assertEqual(self.sleeps[0], 1.0)

    def test_retries_429_after_retry_after_then_succeeds(self):
        """At capacity Juvid answers 429 systemone_overloaded with Retry-After (PF-6821)."""
        self.api.script[("POST", "/api/v1/systemone/jobs")] = [
            (429, {"detail": "at capacity", "code": "systemone_overloaded"}, {"Retry-After": "15"})
        ]
        code, out = self.run_cli("ask", "--video", self.url("a.mp4"), "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(out["job"]["status"], "succeeded")
        self.assertEqual(len(self.posts("/systemone/jobs")), 2)
        self.assertEqual(self.sleeps[0], 15.0)

    def test_quota_exceeded_stops_batch(self):
        self.api.script[("POST", "/api/v1/systemone/jobs")] = [
            (202, {"job_id": "a", "status": "queued"}),
            (422, {"detail": "quota", "code": "quota_exceeded_videos"}),
        ]
        self.api.jobs["a"] = 0
        code, out = self.run_cli(
            "ask", "--questions", QUESTIONS,
            "--video", self.url("1.mp4"), "--video", self.url("2.mp4"),
            "--video", self.url("3.mp4"),
        )
        self.assertEqual(code, 0)  # one video succeeded
        self.assertEqual(out["results"][0]["job"]["status"], "succeeded")
        self.assertEqual(out["results"][1]["error"]["code"], "quota_exceeded_videos")
        self.assertEqual(out["skipped"], [self.url("3.mp4")])
        self.assertEqual(len(self.posts("/systemone/jobs")), 2)  # no retry on 422
        # The upload made for the video that got no job is cleaned up too.
        deletes = [c["path"] for c in self.api.calls if c["method"] == "DELETE"]
        self.assertEqual(deletes, ["/api/v1/systemone/uploads/up1"] * 2)

    def test_failed_job_exits_nonzero(self):
        self.api.script[("GET", "/api/v1/systemone/jobs/job1")] = [
            (200, {"job_id": "job1", "status": "failed", "model": "m", "result": None, "error": "unreadable",
                   "created_at": "x", "updated_at": "x"})
        ]
        code, out = self.run_cli("ask", "--video", self.url("a.mp4"), "--questions", QUESTIONS)
        self.assertEqual(code, 1)
        self.assertEqual(out["job"]["error"], "unreadable")

    def test_dry_run_calls_nothing(self):
        code, out = self.run_cli("ask", "--dry-run", "--questions", QUESTIONS,
                                 "--video", self.url("1.mp4"), "--video", "video:abc")
        self.assertEqual(code, 0)
        self.assertEqual(out["videos_charged"], 2)
        self.assertEqual(out["requests"][0]["video"], {"upload_id": f"<upload of {self.url('1.mp4')}>"})
        self.assertEqual(out["requests"][1]["video"], {"video_id": "abc"})
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.api.downloads, [])

    def test_text_sync(self):
        code, out = self.run_cli("text", "--state", "hello", "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(out["answers"]["violence"]["type"], "noul")

    def test_invalid_questions_rejected_locally(self):
        bad = json.dumps({"q": {"type": "score", "instructions": "x", "criteria": ["only one"]}})
        code, out = self.run_cli("ask", "--video", self.url("1.mp4"), "--questions", bad)
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "usage_error")
        self.assertEqual(self.api.calls, [])

    def test_bad_video_spec(self):
        code, out = self.run_cli("ask", "--video", "/no/such/file.mp4", "--questions", QUESTIONS)
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "usage_error")

    def test_missing_key_never_calls_api(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), unittest.mock.patch.dict("os.environ", {"JUVID_API_KEY": ""}):
            code = juvid.main(["job", "list"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "missing_api_key")

    def _batch_dir(self) -> Path:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        patcher = unittest.mock.patch.object(juvid, "BATCH_DIR", Path(d.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        return Path(d.name)

    def test_no_wait_then_wait_reports_progress_then_result(self):
        batch_dir = self._batch_dir()
        self.api.polls_before_done = 2
        code, out = self.run_cli("ask", "--no-wait", "--video", self.url("a.mp4"),
                                 "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(out["status"], "running")
        self.assertEqual((out["done"], out["total"]), (0, 1))
        batch = out["batch"]
        self.assertTrue((batch_dir / f"{batch}.json").is_file())

        code, out = self.run_cli("wait", batch, "--for", "0")  # poll 1: processing
        self.assertEqual(code, 0)
        self.assertEqual(out["status"], "running")
        self.assertEqual(out["jobs"][0]["status"], "processing")
        self.assertIsInstance(out["elapsed_s"], int)

        code, out = self.run_cli("wait", batch, "--for", "0")  # poll 2... until done
        while out.get("status") == "running":
            code, out = self.run_cli("wait", batch, "--for", "0")
        self.assertEqual(code, 0)
        self.assertEqual(out["job"]["status"], "succeeded")
        self.assertFalse((batch_dir / f"{batch}.json").exists())
        self.assertNotIn(KEY, "".join(p.read_text() for p in batch_dir.glob("*")))

    def test_no_wait_deletes_upload_only_when_job_ends(self):
        self._batch_dir()
        self.api.polls_before_done = 1
        with tempfile.TemporaryDirectory() as d:
            clip = Path(d) / "clip.mp4"
            clip.write_bytes(b"x")
            _, out = self.run_cli("ask", "--no-wait", "--video", str(clip), "--questions", QUESTIONS)
        deletes = lambda: [c for c in self.api.calls if c["method"] == "DELETE"]  # noqa: E731
        self.assertEqual(deletes(), [])
        _, out = self.run_cli("wait", out["batch"], "--for", "0")
        self.assertEqual(out["status"], "running")
        self.assertEqual(deletes(), [])
        _, out = self.run_cli("wait", out["batch"], "--for", "0")
        self.assertEqual(out["job"]["status"], "succeeded")
        self.assertEqual([c["path"] for c in deletes()], ["/api/v1/systemone/uploads/up1"])

    def test_wait_waits_up_to_for_seconds_within_one_call(self):
        self._batch_dir()
        self.api.polls_before_done = 3
        _, out = self.run_cli("ask", "--no-wait", "--video", self.url("a.mp4"),
                              "--questions", QUESTIONS)
        code, out = self.run_cli("wait", out["batch"], "--for", "600")  # fake sleep: returns when done
        self.assertEqual(out["job"]["status"], "succeeded")
        self.assertTrue(self.sleeps)

    def test_wait_rejects_bad_batch_id(self):
        self._batch_dir()
        code, out = self.run_cli("wait", "../../etc/passwd")
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "usage_error")

    def test_key_is_not_printed(self):
        self.api.script[("GET", "/api/v1/systemone/jobs")] = [(401, {"detail": "bad key", "code": "unauthorized"})]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            juvid.main(["job", "list"], client_factory=self.client)
        self.assertNotIn(KEY, out.getvalue())



if __name__ == "__main__":
    unittest.main()
