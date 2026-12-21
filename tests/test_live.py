"""Tests for `juvid.py live`: WebSocket framing, HLS playlists, and a session against a scripted server.
Standard library only.

Run: python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import queue
import socket
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins/juvid/skills/ask-video/scripts"))

import juvid  # noqa: E402

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=852x480
480/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1920x1080
1080/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720
720/index.m3u8
"""


def media(first: int, n: int, *, fmp4: bool = True, key: str = "", ended: bool = False, dur: float = 2.0) -> str:
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    if key:
        lines.append(f"#EXT-X-KEY:METHOD={key},URI=\"k.bin\"")
    if fmp4:
        lines.append('#EXT-X-MAP:URI="init.mp4"')
    for i in range(first, first + n):
        lines += [f"#EXTINF:{dur},", f"seg{i}.{'m4s' if fmp4 else 'ts'}"]
    if ended:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


class Fetch:
    def __init__(self, pages: dict[str, object]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        page = self.pages[url.rsplit("/", 1)[-1]]
        if callable(page):
            page = page()
        return page if isinstance(page, bytes) else str(page).encode()


class FramingTest(unittest.TestCase):
    def test_frames_round_trip_through_a_socket_pair(self) -> None:
        a, b = socket.socketpair()
        ws = juvid.WebSocket(a)
        for size in (0, 5, 200, 70000):
            payload = bytes(range(256)) * (size // 256 + 1)
            # Send from another thread: a frame larger than the socket buffer blocks until it is read.
            t = threading.Thread(target=b.sendall, args=(juvid.WebSocket.frame(0x2, payload[:size]),))
            t.start()
            self.assertEqual(ws.recv(), payload[:size])
            t.join()
        b.sendall(juvid.WebSocket.frame(0x1, "héllo".encode(), mask=False))
        self.assertEqual(ws.recv(), "héllo")

    def test_ping_is_answered_and_close_raises_with_its_code(self) -> None:
        a, b = socket.socketpair()
        ws = juvid.WebSocket(a)
        b.sendall(juvid.WebSocket.frame(0x9, b"p", mask=False)
                  + juvid.WebSocket.frame(0x8, b"\x11\x99gone", mask=False))
        with self.assertRaises(juvid.WebSocketClosed) as e:
            ws.recv()
        self.assertEqual((e.exception.code, e.exception.reason), (4505, "gone"))
        # The other end gets a pong (skipped by recv), then the close echo with the same code.
        with self.assertRaises(juvid.WebSocketClosed) as echo:
            juvid.WebSocket(b).recv()
        self.assertEqual(echo.exception.code, 4505)

    def test_live_url_follows_the_api_base(self) -> None:
        self.assertEqual(juvid.live_url("https://juvid.ai/api"), "wss://juvid.ai/api/v1/ask/live")
        self.assertEqual(juvid.live_url("http://127.0.0.1:8000/"), "ws://127.0.0.1:8000/v1/ask/live")


class HlsTest(unittest.TestCase):
    def test_variant_is_the_tallest_at_or_under_the_limit(self) -> None:
        base = "https://cdn.example/live/master.m3u8"
        self.assertEqual(juvid.pick_variant(MASTER, base, 720), "https://cdn.example/live/720/index.m3u8")
        self.assertEqual(juvid.pick_variant(MASTER, base, 480), "https://cdn.example/live/480/index.m3u8")
        self.assertEqual(juvid.pick_variant(MASTER, base, 240), "https://cdn.example/live/480/index.m3u8")

    def test_segments_start_at_the_live_edge_and_come_once(self) -> None:
        page = {"v": media(10, 3)}
        fetch = Fetch({"master.m3u8": MASTER, "index.m3u8": lambda: page["v"], "init.mp4": b"INIT",
                       **{f"seg{i}.m4s": f"S{i}".encode() for i in range(10, 20)}})
        clock = iter([100.0, 102.0, 104.0, 106.0])
        hls = juvid.HlsSegments("https://cdn.example/live/master.m3u8", 720, fetch=fetch, clock=lambda: next(clock))
        clips, wait = hls.poll()
        self.assertEqual([c["data"] for c in clips], [b"INITS12"])
        self.assertEqual((clips[0]["start_ms"], clips[0]["end_ms"], wait), (98000, 100000, 1.0))
        page["v"] = media(11, 4)
        clips, _ = hls.poll()
        self.assertEqual([c["data"] for c in clips], [b"INITS13", b"INITS14"])
        # Clips follow on by their durations, with no gap or overlap.
        self.assertEqual([(c["start_ms"], c["end_ms"]) for c in clips], [(100000, 102000), (102000, 104000)])
        self.assertEqual(fetch.calls.count("https://cdn.example/live/720/init.mp4"), 1)

    def test_mpeg_ts_segments_are_sent_alone(self) -> None:
        fetch = Fetch({"index.m3u8": media(0, 2, fmp4=False), "seg1.ts": b"TS1"})
        clips, _ = juvid.HlsSegments("https://cdn.example/index.m3u8", 480, fetch=fetch).poll()
        self.assertEqual([(c["data"], c["mime_type"]) for c in clips], [(b"TS1", "video/mp2t")])

    def test_encrypted_and_long_segment_streams_are_refused(self) -> None:
        fetch = Fetch({"index.m3u8": media(0, 1, key="AES-128")})
        with self.assertRaises(juvid.ApiError) as e:
            juvid.HlsSegments("https://cdn.example/index.m3u8", 480, fetch=fetch).poll()
        self.assertEqual(e.exception.code, "source_encrypted")
        fetch = Fetch({"index.m3u8": media(0, 1, dur=20.0)})
        with self.assertRaises(juvid.ApiError) as e:
            juvid.HlsSegments("https://cdn.example/index.m3u8", 480, fetch=fetch).poll()
        self.assertEqual(e.exception.code, "segment_too_long")

    def test_a_page_that_is_not_a_playlist_is_refused(self) -> None:
        with self.assertRaises(juvid.ApiError) as e:
            juvid.HlsSegments("https://cdn.example/x", 480, fetch=Fetch({"x": "<html>"}))
        self.assertEqual(e.exception.code, "source_unreadable")


class ScriptedServer:
    """Stands in for the gateway: ready after start, two answers per clip, closed after stop."""

    def __init__(self, *, refuse: int | None = None, fatal_after: int | None = None) -> None:
        self.inbox: queue.Queue = queue.Queue()
        self.sent: list[object] = []
        self.refuse, self.fatal_after = refuse, fatal_after
        self.headers: dict[str, str] = {}
        self.url = ""
        self.clips = 0
        self.lock = threading.Lock()

    def connect(self, url: str, headers: dict[str, str]) -> "ScriptedServer":
        self.url, self.headers = url, headers
        return self

    def send_json(self, obj) -> None:
        self.sent.append(obj)
        if obj["type"] == "start":
            if self.refuse:
                self.inbox.put(juvid.WebSocketClosed(self.refuse, "a live session is already running"))
            else:
                self.inbox.put({"type": "ready", "session_id": "s1"})
                self.inbox.put({"type": "status", "status": "ready"})
        elif obj["type"] == "stop":
            self.inbox.put({"type": "closed", "reason": "client", "archived": self.clips, "archive_failed": 0})

    def send_message_pair(self, obj, data: bytes) -> None:
        self.sent.append((obj, data))
        self.clips += 1
        for tick in (0, 1):
            self.inbox.put({"type": "answers", "index": obj["index"], "tick": tick, "ticks": 2, "answers": {}})
        if self.fatal_after and self.clips >= self.fatal_after:
            self.inbox.put({"type": "error", "code": "insufficient_credits", "fatal": True})
            self.inbox.put({"type": "closed", "reason": "credits", "archived": self.clips, "archive_failed": 0})

    def recv(self):
        item = self.inbox.get(timeout=5)
        if isinstance(item, Exception):
            raise item
        return json.dumps(item)

    def close(self, code: int = 1000) -> None:
        pass


class FakeSegments:
    def __init__(self, rounds: int, ended: bool = False) -> None:
        self.url = "https://cdn.example/secret-token/720/index.m3u8"
        self.rounds, self.n = rounds, 0
        self.ended_after = ended

    def __call__(self, url: str, height: int) -> "FakeSegments":
        return self

    @property
    def ended(self) -> bool:
        return self.ended_after and self.n >= self.rounds

    def poll(self):
        if self.n >= self.rounds:
            return [], 0.01
        self.n += 1
        return [{"data": b"x", "start_ms": self.n * 2000, "end_ms": self.n * 2000 + 2000, "mime_type": "video/mp4"}], 0.01


class LiveSessionTest(unittest.TestCase):
    def run_live(self, server: ScriptedServer, segs: FakeSegments, **kw):
        lines: list[dict] = []
        out = juvid.live("https://juvid.ai/api", "jv_live_k", "https://cdn.example/m.m3u8", {"q": {}},
                         state="s", connect=server.connect, segments=segs, emit=lines.append, **kw)
        return out, lines

    def test_a_stream_that_ends_is_stopped_and_summarized(self) -> None:
        server = ScriptedServer()
        out, lines = self.run_live(server, FakeSegments(3, ended=True))
        self.assertEqual(server.url, "wss://juvid.ai/api/v1/ask/live")
        self.assertEqual(server.headers["Authorization"], "Bearer jv_live_k")
        kinds = [m["type"] for m in server.sent if isinstance(m, dict)]
        self.assertEqual(kinds, ["start", "stop"])
        self.assertEqual([o["index"] for o, _ in (m for m in server.sent if isinstance(m, tuple))], [0, 1, 2])
        self.assertEqual(out["clips_sent"], 3)
        self.assertEqual(out["answers"], 6)
        self.assertEqual(out["stopped_by"], "stream_ended")
        self.assertEqual(out["closed"]["reason"], "client")
        self.assertEqual(out["source"], "cdn.example")  # no token from the path
        self.assertEqual([m["type"] for m in lines][-1], "closed")
        self.assertFalse(juvid._failed(out))

    def test_duration_stops_the_session(self) -> None:
        out, _ = self.run_live(ScriptedServer(), FakeSegments(10_000), duration=0.05)
        self.assertEqual(out["stopped_by"], "duration")

    def test_a_fatal_error_stops_sending(self) -> None:
        server = ScriptedServer(fatal_after=2)
        out, lines = self.run_live(server, FakeSegments(50))
        self.assertEqual(out["error"], "insufficient_credits")
        self.assertEqual(out["closed"]["reason"], "credits")
        self.assertLessEqual(out["clips_sent"], 3)
        self.assertNotIn("stop", [m["type"] for m in server.sent if isinstance(m, dict)])
        self.assertIn({"type": "error", "code": "insufficient_credits", "fatal": True}, lines)

    def test_a_refused_session_is_an_error_with_the_close_code(self) -> None:
        with self.assertRaises(juvid.ApiError) as e:
            self.run_live(ScriptedServer(refuse=4409), FakeSegments(1))
        self.assertEqual((e.exception.status, e.exception.code), (409, "session_limit"))


if __name__ == "__main__":
    unittest.main()
