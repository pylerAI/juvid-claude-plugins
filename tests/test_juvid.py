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
import time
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
        # An older gateway serves only /api/v1/systemone and answers 403 with no code on /api/v1/ask.
        self.legacy_only = False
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
        if path.startswith("/api/v1/ask") and self.legacy_only:
            return 403, {"detail": "api key not permitted for this path"}
        if path.startswith("/api/v1/systemone"):
            if not self.legacy_only:
                return 404, {"detail": "not found", "code": None}
            path = "/api/v1/ask" + path[len("/api/v1/systemone"):]
        queued = self.script.get((method, path))
        if queued:
            return queued.pop(0)
        if method == "POST" and path == "/api/v1/ask":
            return 200, RESULT
        if method == "POST" and path == "/api/v1/ask/jobs":
            job_id = f"job{len(self.jobs) + 1}"
            self.jobs[job_id] = 0
            return 202, {"job_id": job_id, "status": "queued"}
        if method == "GET" and path == "/api/v1/ask/jobs":
            return 200, {"items": [], "next_cursor": None}
        if method == "GET" and path.startswith("/api/v1/ask/jobs/"):
            job_id = path.rsplit("/", 1)[1]
            self.jobs[job_id] += 1
            done = self.jobs[job_id] > self.polls_before_done
            return 200, {"job_id": job_id, "status": "succeeded" if done else "processing", "model": "m",
                         "result": RESULT if done else None, "error": None,
                         "created_at": "2026-11-27T00:00:00Z", "updated_at": "2026-11-27T00:00:01Z"}
        if method == "POST" and path == "/api/v1/ask/uploads":
            return 201, {"upload_id": "up1", "filename": "clip.mp4", "size_bytes": 4,
                         "content_type": "video/mp4", "created_at": "2026-11-27T00:00:00Z"}
        if method == "DELETE" and path.startswith("/api/v1/ask/uploads/"):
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

    def deletes(self) -> list[str]:
        return [c["path"] for c in self.api.calls if c["method"] == "DELETE"]

    # --- upload: free, keeps the upload ------------------------------------------------

    def test_upload_url_downloads_then_uploads_without_job(self):
        code, out = self.run_cli("upload", self.url("a.mp4"))
        self.assertEqual(code, 0)
        self.assertEqual(out["upload_id"], "up1")
        self.assertEqual(out["ref"], "upload:up1")
        # The URL is fetched without the API key, then uploaded. No job, no delete.
        self.assertEqual(len(self.api.downloads), 1)
        self.assertNotIn("Authorization", self.api.downloads[0]["headers"])
        upload = self.posts("/ask/uploads")[0]
        self.assertIn(MEDIA, upload["body"])
        self.assertIn(b'filename="a.mp4"', upload["body"])
        self.assertEqual(self.posts("/ask/jobs"), [])
        self.assertEqual(self.deletes(), [])

    def test_upload_local_file(self):
        with tempfile.TemporaryDirectory() as d:
            clip = Path(d) / 'clip "1".mp4'
            clip.write_bytes(b"\x00\x01\x02\x03")
            code, out = self.run_cli("upload", str(clip))
        self.assertEqual(code, 0)
        self.assertEqual(out["ref"], "upload:up1")
        upload = self.posts("/ask/uploads")[0]
        self.assertEqual(upload["length"], len(upload["body"]))  # Content-Length is exact
        self.assertIn(b"\x00\x01\x02\x03", upload["body"])
        self.assertIn(b'filename="clip %221%22.mp4"', upload["body"])
        self.assertEqual(self.posts("/ask/jobs"), [])

    def test_upload_url_without_extension_named_from_content_type(self):
        self.api.media["/media/stream"] = (200, "video/webm", MEDIA)
        code, _ = self.run_cli("upload", self.url("stream"))
        self.assertEqual(code, 0)
        self.assertIn(b'filename="stream.webm"', self.posts("/ask/uploads")[0]["body"])

    def test_upload_web_page_fails_before_upload(self):
        self.api.media["/media/watch.mp4"] = (200, "text/html; charset=utf-8", b"<html></html>")
        code, out = self.run_cli("upload", self.url("watch.mp4"))
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "download_failed")
        self.assertEqual(self.api.calls, [])

    def test_upload_unknown_type_fails(self):
        self.api.media["/media/blob"] = (200, "", MEDIA)
        code, out = self.run_cli("upload", self.url("blob"))
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "download_failed")
        self.assertEqual(self.api.calls, [])

    def test_upload_several_continues_past_a_failed_download(self):
        self.api.media["/media/gone.mp4"] = (404, "text/plain", b"nope")
        code, out = self.run_cli("upload", self.url("gone.mp4"), self.url("ok.mp4"))
        self.assertEqual(code, 0)
        self.assertEqual(out["uploads"][0]["error"]["code"], "download_failed")
        self.assertIn("404", out["uploads"][0]["error"]["detail"])
        self.assertEqual(out["uploads"][1]["ref"], "upload:up1")
        self.assertNotIn("skipped", out)

    def test_upload_limit_stops_the_rest(self):
        self.api.script[("POST", "/api/v1/ask/uploads")] = [
            (422, {"detail": "full", "code": "ask_upload_limit_reached"})
        ]
        code, out = self.run_cli("upload", self.url("1.mp4"), self.url("2.mp4"))
        self.assertEqual(code, 1)
        self.assertEqual(out["uploads"][0]["error"]["code"], "ask_upload_limit_reached")
        self.assertEqual(out["skipped"], [self.url("2.mp4")])
        self.assertEqual(len(self.posts("/ask/uploads")), 1)

    def test_upload_bad_path_calls_nothing(self):
        code, out = self.run_cli("upload", "/no/such/file.mp4")
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "usage_error")
        self.assertEqual(self.api.calls, [])

    def test_progress_line_reports_percent_speed_and_time_left(self):
        now = [0.0]
        seen: list[dict] = []
        prog = juvid.Progress("uploading", "/tmp/clip.mp4", on_update=seen.append, clock=lambda: now[0])
        stderr = contextlib.redirect_stderr(io.StringIO())
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)
        now[0] = 10.0
        prog(50 * juvid.MB, 100 * juvid.MB)
        self.assertEqual(seen[-1]["percent"], 50)
        self.assertEqual(seen[-1]["mb_per_s"], 5.0)
        self.assertEqual(seen[-1]["eta_s"], 10)
        self.assertEqual(juvid.Progress.line(seen[-1]),
                         "uploading clip.mp4: 50% (50.0/100.0 MB, 5.0 MB/s, ~0m 10s left)")
        prog(60 * juvid.MB, 100 * juvid.MB)  # too soon after the last update: skipped
        self.assertEqual(len(seen), 1)
        prog(100 * juvid.MB, 100 * juvid.MB)  # the last one is always reported
        self.assertEqual(seen[-1]["percent"], 100)
        self.assertNotIn("left", juvid.Progress.line(seen[-1]))

    def test_upload_reports_download_and_upload_progress(self):
        seen: list[dict] = []
        with contextlib.redirect_stderr(io.StringIO()):
            out = juvid.upload_videos(self.client(), [self.url("a.mp4")], folder_id=None, on_progress=seen.append)
        self.assertEqual(out["ref"], "upload:up1")
        self.assertEqual([i["phase"] for i in seen], ["downloading", "uploading"])
        self.assertEqual(seen[-1]["percent"], 100)

    def test_upload_no_wait_then_wait_reports_progress_then_result(self):
        batch_dir = self._batch_dir()
        env = {"JUVID_API_KEY": KEY, "JUVID_API_BASE": self.api.base}
        with unittest.mock.patch.dict("os.environ", env):
            code, out = self.run_cli("upload", "--no-wait", self.url("a.mp4"))
            self.assertEqual(code, 0)
            self.assertEqual((out["kind"], out["status"]), ("upload", "running"))
            batch = out["batch"]
            for _ in range(100):  # the worker is a real process; give it up to ~10 s
                code, out = self.run_cli("wait", batch, "--for", "0")
                if out.get("status") != "running":
                    break
                time.sleep(0.1)
        self.assertEqual(code, 0)
        self.assertEqual(out["ref"], "upload:up1")
        self.assertFalse((batch_dir / f"{batch}.json").exists())
        self.assertEqual(self.posts("/ask/jobs"), [])

    def test_upload_no_wait_rejects_bad_path_before_starting(self):
        self._batch_dir()
        code, out = self.run_cli("upload", "--no-wait", "/no/such/file.mp4")
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "usage_error")

    def test_wait_reports_dead_upload_worker(self):
        batch_dir = self._batch_dir()
        (batch_dir / "0123456789ab.json").write_text(json.dumps(
            {"batch": "0123456789ab", "kind": "upload", "submitted_at": 0, "sources": ["x.mp4"],
             "folder_id": None, "progress": None, "pid": 2**22 + 12345}))
        code, out = self.run_cli("wait", "0123456789ab", "--for", "0")
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "upload_worker_died")

    # --- ask: stored videos only, charged to credits, never deletes uploads -----------------------

    def test_ask_upload_id_queues_and_keeps_upload(self):
        code, out = self.run_cli("ask", "--video", "upload:up1", "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(out["job"]["status"], "succeeded")
        self.assertEqual(out["job"]["result"]["answers"]["violence"]["noul"], 0.04)
        body = json.loads(self.posts("/ask/jobs")[0]["body"])
        self.assertEqual(body["video"], {"upload_id": "up1"})
        self.assertNotIn("model", body)
        self.assertEqual(self.posts("/ask/uploads"), [])
        self.assertEqual(self.deletes(), [])  # kept for the next question

    def test_ask_video_id(self):
        code, _ = self.run_cli("ask", "--video", "video:v9", "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.posts("/ask/jobs")[0]["body"])["video"], {"video_id": "v9"})

    def test_ask_rejects_url_and_file_without_calling_api(self):
        with tempfile.TemporaryDirectory() as d:
            clip = Path(d) / "clip.mp4"
            clip.write_bytes(b"x")
            for video in (self.url("a.mp4"), str(clip)):
                code, out = self.run_cli("ask", "--video", video, "--questions", QUESTIONS)
                self.assertEqual(code, 1)
                self.assertEqual(out["error"]["code"], "usage_error")
                self.assertIn("upload it first", out["error"]["detail"])
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.api.downloads, [])

    def test_ask_rejects_one_bad_video_before_queueing_any(self):
        code, out = self.run_cli("ask", "--questions", QUESTIONS,
                                 "--video", "upload:up1", "--video", self.url("b.mp4"))
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "usage_error")
        self.assertEqual(self.api.calls, [])

    def test_retries_503_then_succeeds(self):
        self.api.script[("POST", "/api/v1/ask/jobs")] = [(503, {"detail": "busy", "code": "ask_unavailable"})]
        code, out = self.run_cli("ask", "--video", "upload:up1", "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.posts("/ask/jobs")), 2)
        self.assertEqual(self.sleeps[0], 1.0)

    def test_retries_429_after_retry_after_then_succeeds(self):
        """At capacity Juvid answers 429 ask_overloaded with Retry-After."""
        self.api.script[("POST", "/api/v1/ask/jobs")] = [
            (429, {"detail": "at capacity", "code": "ask_overloaded"}, {"Retry-After": "15"})
        ]
        code, out = self.run_cli("ask", "--video", "upload:up1", "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(out["job"]["status"], "succeeded")
        self.assertEqual(len(self.posts("/ask/jobs")), 2)
        self.assertEqual(self.sleeps[0], 15.0)

    def test_insufficient_credits_stops_batch(self):
        self.api.script[("POST", "/api/v1/ask/jobs")] = [
            (202, {"job_id": "a", "status": "queued"}),
            (402, {"detail": "no credit", "code": "insufficient_credits"}),
        ]
        self.api.jobs["a"] = 0
        code, out = self.run_cli(
            "ask", "--questions", QUESTIONS,
            "--video", "upload:u1", "--video", "upload:u2", "--video", "upload:u3",
        )
        self.assertEqual(code, 0)  # one video succeeded
        self.assertEqual(out["results"][0]["job"]["status"], "succeeded")
        self.assertEqual(out["results"][1]["error"]["code"], "insufficient_credits")
        self.assertEqual(out["skipped"], ["upload:u3"])
        self.assertEqual(len(self.posts("/ask/jobs")), 2)  # no retry on 422
        self.assertEqual(self.deletes(), [])

    def test_failed_job_exits_nonzero(self):
        self.api.script[("GET", "/api/v1/ask/jobs/job1")] = [
            (200, {"job_id": "job1", "status": "failed", "model": "m", "result": None, "error": "unreadable",
                   "created_at": "x", "updated_at": "x"})
        ]
        code, out = self.run_cli("ask", "--video", "upload:up1", "--questions", QUESTIONS)
        self.assertEqual(code, 1)
        self.assertEqual(out["job"]["error"], "unreadable")

    def test_dry_run_calls_nothing(self):
        code, out = self.run_cli("ask", "--dry-run", "--questions", QUESTIONS,
                                 "--video", "upload:up1", "--video", "video:abc")
        self.assertEqual(code, 0)
        self.assertEqual(out["requests_charged"], 2)
        self.assertEqual(out["requests"][0]["video"], {"upload_id": "up1"})
        self.assertEqual(out["requests"][1]["video"], {"video_id": "abc"})
        self.assertEqual(self.api.calls, [])

    # --- older gateway: /v1/systemone only ----------------------------------------------

    def test_ask_falls_back_to_systemone_on_older_gateway(self):
        self.api.legacy_only = True
        code, out = self.run_cli("ask", "--video", "upload:up1", "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(out["job"]["status"], "succeeded")
        paths = [c["path"].split("?")[0] for c in self.api.calls]
        self.assertEqual(paths[0], "/api/v1/ask/jobs")  # tried the current name first, once
        self.assertTrue(all(p.startswith("/api/v1/systemone") for p in paths[1:]))
        self.assertEqual(len([p for p in paths if p.endswith("/jobs")]), 2)

    def test_upload_checks_the_name_before_sending_the_file(self):
        self.api.legacy_only = True
        code, out = self.run_cli("upload", self.url("a.mp4"))
        self.assertEqual(code, 0)
        self.assertEqual(out["ref"], "upload:up1")
        uploads = [c for c in self.api.calls if c["method"] == "POST"]
        self.assertEqual([c["path"] for c in uploads], ["/api/v1/systemone/uploads"])  # the file went once

    def test_current_gateway_uses_ask_only(self):
        self.run_cli("ask", "--video", "upload:up1", "--questions", QUESTIONS)
        self.assertTrue(all(c["path"].startswith("/api/v1/ask") for c in self.api.calls))

    def test_403_with_a_code_is_not_a_wrong_route(self):
        self.api.script[("POST", "/api/v1/ask/jobs")] = [(403, {"detail": "not enabled", "code": "ask_not_enabled"})]
        code, out = self.run_cli("ask", "--video", "upload:up1", "--questions", QUESTIONS)
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "ask_not_enabled")
        self.assertFalse([c for c in self.api.calls if "/systemone" in c["path"]])

    def test_too_many_questions_rejected_locally(self):
        many = json.dumps({f"q{i}": {"type": "noul", "instructions": "x"} for i in range(juvid.MAX_QUESTIONS + 1)})
        code, out = self.run_cli("ask", "--video", "upload:up1", "--questions", many)
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "usage_error")
        self.assertEqual(self.api.calls, [])

    def test_text_sync(self):
        code, out = self.run_cli("text", "--state", "hello", "--questions", QUESTIONS)
        self.assertEqual(code, 0)
        self.assertEqual(out["answers"]["violence"]["type"], "noul")

    def test_invalid_questions_rejected_locally(self):
        bad = json.dumps({"q": {"type": "score", "instructions": "x", "criteria": ["only one"]}})
        code, out = self.run_cli("ask", "--video", "upload:up1", "--questions", bad)
        self.assertEqual(code, 1)
        self.assertEqual(out["error"]["code"], "usage_error")
        self.assertEqual(self.api.calls, [])

    def test_bad_video_spec(self):
        code, out = self.run_cli("ask", "--video", "upload:", "--questions", QUESTIONS)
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
        code, out = self.run_cli("ask", "--no-wait", "--video", "upload:up1",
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

    def test_no_wait_never_deletes_upload(self):
        self._batch_dir()
        _, out = self.run_cli("ask", "--no-wait", "--video", "upload:up1", "--questions", QUESTIONS)
        while out.get("status") == "running":
            _, out = self.run_cli("wait", out["batch"], "--for", "0")
        self.assertEqual(out["job"]["status"], "succeeded")
        self.assertEqual(self.deletes(), [])

    def test_wait_waits_up_to_for_seconds_within_one_call(self):
        self._batch_dir()
        self.api.polls_before_done = 3
        _, out = self.run_cli("ask", "--no-wait", "--video", "upload:up1",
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
        self.api.script[("GET", "/api/v1/ask/jobs")] = [(401, {"detail": "bad key", "code": "unauthorized"})]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            juvid.main(["job", "list"], client_factory=self.client)
        self.assertNotIn(KEY, out.getvalue())


if __name__ == "__main__":
    unittest.main()
