---
name: integrate
description: Add Juvid video question-answering calls to the user's own codebase — client code for submitting video jobs, polling or receiving callbacks, uploads, reading typed answers (noul, choice, score, time) and handling credit and retry errors, in the project's language and HTTP library. Use when someone wants to "integrate Juvid", "call the Juvid API from our backend", "add brand-safety checks with Juvid to our upload pipeline", "write a Juvid client", or asks how to use the Juvid API in code. Not for asking about a video right now — use the ask-video skill for that.
---

# Integrate the Juvid API into the user's code

Write production-quality code in the user's repository that calls Juvid. The API contract is in [../ask-video/references/api.md](../ask-video/references/api.md) — read it before writing code. Language patterns are in [references/python.md](references/python.md) and [references/typescript.md](references/typescript.md); for other languages follow the same structure.

## 1. Look before writing

Find out, from the repository, not by asking when the code can tell you:

- Language, framework, HTTP client already in use (httpx/requests, fetch/axios, net/http, ...). Use that; do not add a new HTTP dependency.
- How config and secrets are loaded (settings module, secret manager, env vars). The key goes through the same path.
- Whether there is a job queue / background worker (Celery, RQ, Sidekiq, BullMQ, Cloud Tasks) and a public web server that could receive callbacks.
- Test framework and how existing HTTP clients are mocked.

Ask the user only what the repository cannot answer: which questions to ask about each video, and what to do with the answers.

## 2. Pick the flow

| Situation | Flow |
|---|---|
| Public web endpoint available | `callback_url` on job creation + a callback handler that re-fetches the job by id. Keep a slow poll as a fallback. |
| Background worker, no public endpoint | Create the job, then poll `GET /v1/ask/jobs/{id}` from the worker with backoff (2 s → 10 s cap) and an overall deadline. |
| Short script / CLI | Create + poll inline. |
| Text only | `POST /v1/ask` (synchronous). |

Videos the service already stores at a public URL → `video.url`. Files only on the user's side → `POST /v1/ask/uploads` first, then `video.upload_id`; delete the upload after the job ends (stored uploads count against an organization limit). Videos must be at most 1080p (displayed long side ≤ 1920, short side ≤ 1080); Juvid does not re-encode, so downscale larger videos before sending them. It also accepts only H.264, HEVC, VP9 or AV1 (8- or 10-bit 4:2:0) and MPEG-4 Part 2 or MPEG-2 (8-bit 4:2:0), in MP4, MOV, MKV or WebM; convert anything else (VP8, 4:2:2/4:4:4/12-bit, AVI, MPEG-TS) to H.264 MP4 first. Handle `422 ask_upload_format_unsupported` on upload and a `failed` job whose `error` names an unsupported codec, pixel format or container — neither is charged.

## 3. Rules for the code

- **Secrets:** load the key through the project's existing secret or config path and pass it into the client; the client takes it as an argument and never looks it up itself. Never hard-code it, log it, put it in URLs, or commit it. If the project lists settings in an example file, add an empty entry for it.
- **Base URL** configurable the same way (default `https://juvid.ai/api`).
- **Typed answers:** model the four answer shapes (`noul`, `choice`, `score`, `time`) with the project's typing tools (dataclasses/pydantic, TypeScript types, structs). A `time` answer has `best`/`segments` by default, or `slots` (`[{start, end, p}]`) when the question sets `"output": "slots"`; make those fields optional. Handle `partial_failures` — a question can be missing from `answers`.
- **Errors:**
  - `429`, `502`, `503`, `504` → retry with exponential backoff and jitter, never sooner than `Retry-After`. `429 ask_overloaded` means Juvid is at capacity and `503 ask_unavailable` a temporary outage; neither creates a job or charges, so resending a create request is safe.
  - Network error after sending a create request → do not blindly resend (a job may exist); surface it or reconcile with `GET /v1/ask/jobs`.
  - `402 insufficient_credits` → the prepaid credit balance is used up; stop and alert, never retry in a loop. `403 ask_not_enabled` → the organization is not enabled; stop.
  - Older gateways serve the API only as `/v1/systemone` and answer `403` with no `code` on `/v1/ask`. Use `/v1/ask`; fall back to `/v1/systemone` only on that `403`, if the user needs to reach such a gateway.
  - `400 ask_invalid_request` → a bug in the questions; log `detail`, do not retry.
  - `422 ask_upload_resolution_too_high` on upload, or a job `failed` with `video resolution {w}x{h} exceeds 1080p` → the video is larger than 1080p; do not retry the same file. Surface it, or downscale to 1080p first if the project already transcodes.
  - Job `failed` → record `error`; it was not charged.
- **Idempotency:** store `job_id` with your own record as soon as the job is accepted so a crash does not create a second job.
- **Questions as config:** keep question sets in one module or config file, not scattered through call sites.
- **Callback handler:** accept the POST quickly (2xx), then fetch the job by `job_id` with the API key and use that response. Do not trust the callback body alone.

## 4. Tests

Add tests with the project's mocking approach covering: job accepted → polled → `succeeded` with each answer type parsed; `failed` job; `503` then success (retry); `402 insufficient_credits` (no retry); missing answer in `partial_failures`. Do not hit the real API in tests.

## 5. Finish

Tell the user what you added, which settings to fill in (the key comes from https://juvid.ai/console/api-keys), and that each request is charged to their prepaid Juvid credits by input tokens (`usage.cost_usd` in each answer). Do not run the code against the real API yourself; tell the user how to run it once they have set their key.
