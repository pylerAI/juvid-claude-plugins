# Juvid API reference (systemone)

Base URL: `https://juvid.ai/api` — every path below starts with `/v1`.

Auth: `Authorization: Bearer <JUVID_API_KEY>` (keys start with `jv_live_`). Create and revoke keys at https://juvid.ai/console/api-keys. A Juvid key can call only the `/v1/systemone*` endpoints below.

Errors use `{"detail": "...", "code": "..."}`. `code` is stable; `detail` is for humans.

## Quota

Each `POST /v1/systemone` and each `POST /v1/systemone/jobs` uses one video from the organization's quota. A request that gets no answer — `400`, `404`, `429`, `503`, or a job that ends `failed` — is not charged or is returned. Uploading is free.

| Status / code | Meaning |
|---|---|
| `422 quota_exceeded_videos` | Quota used up. Do not retry. |
| `422 systemone_no_org` | The key belongs to no organization. |

## Request body (shared)

```json
{
  "model": "optional model id; omit for the default",
  "state": "What the questions are about. A string, object or array.",
  "questions": {
    "<question id>": {"type": "noul|choice|score|time", "instructions": "...", "criteria": ...}
  }
}
```

- 1–64 questions. Ids are yours; they are not shown to the model and come back as answer keys.
- Unknown question fields are passed to the model unchanged.
- `output` (`time` only): `"segments"` (default) answers with `best` and `segments`; `"slots"` answers with `slots`, the probability for each slot, so you can cut segments with your own threshold. A model that does not support `slots` rejects the request with `400` (not charged).

| Type | `criteria` | Answer |
|---|---|---|
| `noul` | optional `{"true": "...", "false": "..."}` | `{"type": "noul", "noul": 0.93}` — probability of yes |
| `choice` | required: `{"option": "description" \| null, ...}` (1–255 options) | `{"type": "choice", "choice": "news", "probabilities": {...}, "confidence": 0.8}` |
| `score` | required: list of 2–10 level descriptions, lowest first | `{"type": "score", "score": 0.80, "legend": {"0": "calm", "1": "uneasy", "2": "dangerous"}, "probabilities": {"0": 0.33, "1": 0.54, "2": 0.13}, "confidence": 0.31}` — `score` is the probability-weighted level (a float from 0 to levels−1), not an index; the most likely level is the argmax of `probabilities` |
| `time` | optional; video jobs only | Default: `{"type": "time", "presence": 0.9997, "best": {"start": 0.0, "end": 10.0, "score": 0.82} \| null, "segments": [{"start": 0.0, "end": 9.0, "score": 0.82}], "resolution_s": 1.0}` — seconds; each segment is roughly a run of slots above 0.5 (the server may bridge a short dip); `segments` may be empty and `best` null when nothing is found. With `"output": "slots"`: `{"type": "time", "presence": 0.92, "slots": [{"start": 0.0, "end": 0.976, "p": 0.92}, ...], "resolution_s": 0.976}` — every slot in time order, no `best` or `segments` |

`probabilities` of `choice` sum to about 1 over the options; `confidence` is optional.

`resolution_s` is the slot length in seconds, the precision of every boundary. It is close to but not exactly 1, so slot boundaries drift from whole seconds over a long video.

## `POST /v1/systemone` — synchronous, no video

Body: the shared body. Returns `200`:

```json
{"id": "systemone-...", "created": 1795755658, "model": "...", "answers": {"<id>": {...}},
 "usage": {"input_tokens": 122, "output_tokens": 0}, "diagnostics": null, "partial_failures": null}
```

`created` is Unix seconds. Questions that failed appear only in `partial_failures` (null when none failed). Ignore `diagnostics`. Sending `videos` here returns `422 systemone_video_requires_job`.

| Status / code | Meaning |
|---|---|
| `400 systemone_invalid_request` | The model rejected the request; `detail` says why. Not charged. |
| `404 systemone_model_not_found` | `model` is not served. Not charged. |
| `429 systemone_overloaded` | At capacity. Not charged. Wait `Retry-After` seconds, then retry with backoff. |
| `503 systemone_unavailable` | Temporarily unavailable. Not charged. Wait `Retry-After` seconds, then retry with backoff. |

## `POST /v1/systemone/jobs` — video, asynchronous

Body: the shared body plus

```json
{
  "video": {"url": "https://..."},
  "callback_url": "https://your.service/juvid-callback"
}
```

`video` holds exactly one of:

- `url` — public http(s) URL of the video file
- `upload_id` — from `POST /v1/systemone/uploads`
- `video_id` — a video in your library

Videos must be at most 1080p: the displayed size (after rotation) has a long side ≤ 1920 and a short side ≤ 1080, so portrait 1080×1920 is fine. Videos up to 1080p are analyzed as they are; the server does not re-encode them. A job whose video is larger (for example a 4K `video.url`) ends `failed` with `error` `video resolution {w}x{h} exceeds 1080p` (not charged). The format must be one of H.264, HEVC, VP9 or AV1 (8- or 10-bit 4:2:0) and MPEG-4 Part 2 or MPEG-2 (8-bit 4:2:0), in MP4, MOV, MKV or WebM, for `url`, `upload_id` and `video_id` alike; any other format ends `failed` with an `error` such as `video codec vp8 is not supported; …` (not charged).

Returns `202 {"job_id": "...", "status": "queued"}`. With `callback_url`, the finished job is POSTed there. Treat the callback as a hint: fetch `GET /jobs/{job_id}` before trusting its content, and keep polling as a fallback in case the callback never arrives.

`429 systemone_overloaded` (at capacity) and `503 systemone_unavailable` (temporary outage) mean no job was created and nothing was charged: wait `Retry-After` seconds and send the same request again.

## `GET /v1/systemone/jobs/{job_id}`

```json
{
  "job_id": "...",
  "status": "queued | processing | succeeded | failed",
  "model": "...",
  "result": {"id": "...", "answers": {...}, "partial_failures": {...}},
  "error": null,
  "created_at": "2026-11-27T01:23:45Z",
  "updated_at": "2026-11-27T01:24:30Z"
}
```

`result` is set only when `succeeded`; `error` only when `failed` (not charged). Poll every 2–10 s with backoff, or use `callback_url`.

`GET /v1/systemone/jobs?limit=20&cursor=...` lists jobs newest first (`{"items": [...], "next_cursor": ...}`, `limit` 1–100).

## Uploads

`POST /v1/systemone/uploads` — `multipart/form-data` with `file` (required; `.mp4`, `.m4v`, `.mov`, `.webm`, `.mkv`) and optional `folder_id`. `Content-Length` is required (no chunked transfer). The video must be at most 1080p (see `video` above). The codec is read from the video stream, not the extension, and the video is not re-encoded, so only H.264, HEVC, VP9 or AV1 (8- or 10-bit 4:2:0) and MPEG-4 Part 2 or MPEG-2 (8-bit 4:2:0), in MP4, MOV, MKV or WebM are accepted. Any other format (VP8, 4:2:2, 4:4:4 or 12-bit video, for example) gets `422` `ask_upload_format_unsupported` and is not stored or charged; if the format cannot be read at upload, the file is accepted and the job checks it. The first audio stream is used; a file without audio is judged on the picture only. Returns `201`:

```json
{"upload_id": "...", "folder_id": null, "filename": "clip.mp4", "size_bytes": 1234, "content_type": "video/mp4", "created_at": "...", "playback_url": "..."}
```

| Status / code | Meaning |
|---|---|
| `411 systemone_upload_length_required` | Missing `Content-Length`. |
| `413 systemone_upload_too_large` | File is over the upload size limit. |
| `422 ask_upload_resolution_too_high` | The video is larger than 1080p (`detail`: `video is 3840x2160; uploads are limited to 1080p (1920x1080, either orientation)`). Not stored, not charged. If the server cannot read the size at upload, it accepts the file and the job checks again. |
| `422 systemone_upload_limit_reached` | The organization's upload storage is full. Delete some uploads first. |

- `GET /v1/systemone/uploads?limit=&cursor=&folder_id=` — list
- `GET /v1/systemone/uploads/{upload_id}` — one upload with a fresh `playback_url`
- `DELETE /v1/systemone/uploads/{upload_id}` — `204`. Jobs still using it end `failed` (not charged).

## Folders

- `GET /v1/systemone/folders` — `{"items": [{"folder_id", "name", "upload_count", "created_at"}]}`
- `POST /v1/systemone/folders` `{"name": "..."}` — `201`; `409` if the name exists
- `DELETE /v1/systemone/folders/{folder_id}` — `204`; `409` if it still holds uploads
