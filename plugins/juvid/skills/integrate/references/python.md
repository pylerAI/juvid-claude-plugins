# Python pattern (httpx)

Adapt names and structure to the project. Swap `httpx` for the client the project already uses.

```python
from __future__ import annotations

import os
import random
import time
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_BASE = "https://juvid.ai/api"
RETRY = {429, 502, 503, 504}


class JuvidError(Exception):
    def __init__(self, status: int, code: str | None, detail: Any) -> None:
        super().__init__(f"{status} {code}: {detail}")
        self.status, self.code, self.detail = status, code, detail


@dataclass
class Segment:
    start: float
    end: float
    score: float


class JuvidClient:
    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE,
                 client: httpx.Client | None = None) -> None:
        # The key comes from the project's own settings or secret store, passed in by the caller.
        self._http = client or httpx.Client(
            base_url=base_url.rstrip("/") + "/v1", headers={"Authorization": f"Bearer {api_key}"}, timeout=60
        )

    def _call(self, method: str, path: str, *, retries: int = 5, **kw: Any) -> Any:
        for attempt in range(retries + 1):
            r = self._http.request(method, path, **kw)
            if r.status_code in RETRY and attempt < retries:
                ra = r.headers.get("Retry-After")
                delay = int(ra) if ra and ra.isdigit() else min(2**attempt, 30)
                time.sleep(delay + random.random())
                continue
            if r.status_code >= 400:
                body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                raise JuvidError(r.status_code, body.get("code"), body.get("detail", r.text))
            return r.json() if r.content else None

    def create_job(self, video: dict[str, str], questions: dict[str, Any], *,
                   state: str = "A video submitted for review.",
                   callback_url: str | None = None) -> str:
        body: dict[str, Any] = {"state": state, "video": video, "questions": questions}
        if callback_url:
            body["callback_url"] = callback_url
        return self._call("POST", "/ask/jobs", json=body)["job_id"]

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self._call("GET", f"/ask/jobs/{job_id}")

    def wait(self, job_id: str, *, timeout: float = 900) -> dict[str, Any]:
        deadline, interval = time.monotonic() + timeout, 2.0
        while True:
            job = self.get_job(job_id)
            if job["status"] in ("succeeded", "failed"):
                return job
            if time.monotonic() > deadline:
                raise TimeoutError(job_id)
            time.sleep(interval)
            interval = min(interval * 1.5, 10)

    def upload(self, path: str) -> str:
        # httpx sends Content-Length for file uploads; the API rejects chunked bodies.
        # Videos over 1080p raise JuvidError(422, "ask_upload_resolution_too_high", ...).
        with open(path, "rb") as f:
            return self._call("POST", "/ask/uploads", retries=0,
                              files={"file": (os.path.basename(path), f)})["upload_id"]

    def delete_upload(self, upload_id: str) -> None:
        self._call("DELETE", f"/ask/uploads/{upload_id}")


def time_segments(answer: dict[str, Any]) -> list[Segment]:
    return [Segment(**s) for s in answer.get("segments") or []]


def runs_above(answer: dict[str, Any], threshold: float) -> list[tuple[float, float]]:
    """Cut your own segments from a `time` answer asked with `"output": "slots"`."""
    runs: list[tuple[float, float]] = []
    for s in answer.get("slots") or []:
        if s["p"] < threshold:
            continue
        if runs and abs(runs[-1][1] - s["start"]) < 1e-3:
            runs[-1] = (runs[-1][0], s["end"])
        else:
            runs.append((s["start"], s["end"]))
    return runs
```

Reading answers:

```python
client = JuvidClient(settings.juvid_api_key)  # from the project's settings
job = client.wait(job_id)
if job["status"] == "failed":
    log.warning("juvid job %s failed: %s", job_id, job["error"])  # not charged
else:
    answers = job["result"]["answers"]
    missing = job["result"].get("partial_failures") or {}
    violence = answers.get("violence")          # {"type": "noul", "noul": 0.04}
    if violence is not None and violence["noul"] >= 0.5:
        ...
```
