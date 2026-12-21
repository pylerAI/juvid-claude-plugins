---
name: ask-video
description: Ask questions about a video with the Juvid API and report the answers — when something appears (time ranges), yes/no checks, classification, severity scores and brand-safety checks, for one video or a batch. Accepts a video URL, a local video file (.mp4, .mov, .webm, .mkv, .m4v), or an id from the user's Juvid library; files and URLs are uploaded first (free) and can be asked about again without re-uploading. Also analyzes a live HLS stream (.m3u8) second by second. Use when someone asks things like "when does the product show up in this video?", "is this video brand safe?", "what is this video about?", "score these 20 videos for violence", "watch this live stream and tell me when a logo shows up", or mentions Juvid. Needs JUVID_API_KEY. Each video analyzed is charged to the user's prepaid Juvid credits by input tokens; uploading is free.
---

# Ask Juvid about a video

Turn the user's request into Juvid questions, upload the video, run the questions on it with the bundled script, and explain the answers in plain words. Upload and analysis are two separate steps: uploading is free, and only analysis is charged.

The script is `${CLAUDE_SKILL_DIR}/scripts/juvid.py` (Python 3.9+, standard library only). Run it with `python3`. It prints JSON on stdout and progress on stderr. Full API details are in [references/api.md](references/api.md); ready-made question sets are in [references/examples/](references/examples/).

## Rules

- **Never print, log, echo or write the API key anywhere**, including files, commits, command lines and your replies. The script reads it from `JUVID_API_KEY` itself; do not pass it as an argument.
- **Credits:** every video in `ask` is one request charged to the user's prepaid Juvid credits by its input tokens (a `text` request is charged too). `upload` is free. Requests that get no answer (`400`, `402`, `403`, `404`, `429`, `503`, a `failed` job) are not charged. The exact cost is known only afterwards, in `usage.cost_usd`; do not guess an amount. Before `ask`, tell the user how many videos will be charged and get a yes. For a single video they clearly asked about, one short line is enough ("Analyzing 1 video is charged to your Juvid credits — go ahead?"). Never retry a whole batch on your own.
- **A yes covers only the videos it was given for.** A message that gives a new video — including a replacement for one that failed, and even "use this one instead" right after you mentioned the cost — is not a yes. In that turn, run nothing that charges (`upload` and `--dry-run` are fine): say how many videos will be charged, end your turn, and run `ask` only after the user's next reply says yes. When a job fails, do not promise to confirm later; just ask for another video.

  > User: `/path/clip.webm` — use this one instead.
  > You: Analyzing 1 video is charged to your Juvid credits — go ahead?
  > User: yes
  > *(now run)*
- Upload only the files and links the user pointed to. Uploads stay in the user's Juvid storage after analysis so they can be asked about again; the script never deletes them. Delete uploads, folders or jobs only when the user asks.

## 1. Check the key

Run `test -n "$JUVID_API_KEY" && echo set || echo missing` (this prints only whether it is set). If it is missing, stop and tell the user:

- Create a key at https://juvid.ai/console/api-keys, then `export JUVID_API_KEY=...` in the shell that runs Claude Code (or add it to their shell profile) and restart Claude Code.
- No account yet → join at https://juvid.ai/waitlist.

## 2. Write the questions

Questions are a JSON object keyed by an id you choose (answers come back under the same id). Pick the type from what the user wants to know:

| The user wants | Type | Needs |
|---|---|---|
| Yes/no ("is there…", "does it show…") | `noul` | `instructions` |
| One label out of a set (topic, genre, mood) | `choice` | `criteria`: `{"option": "description or null", ...}` |
| A level on an ordered scale (severity, quality) | `score` | `criteria`: list of 2–10 levels, lowest first |
| When / where in the video something happens | `time` | `instructions` (video jobs only) |
| How likely it is at each moment — second by second, a timeline, their own threshold | `time` with `"output": "slots"` | `instructions` |

Write `instructions` as one clear English question about what is visible or audible. Split compound requests into separate questions ("product appears" and "mood is positive" are two questions). Use 1–16 questions per request. Set `--state` to a short sentence of context when it helps ("A sponsored beauty review on YouTube."); otherwise the default is fine.

Example:

```json
{
  "product": {"type": "time", "instructions": "When is a lipstick shown on screen?"},
  "mood": {"type": "choice", "instructions": "What is the overall mood of the video?",
           "criteria": {"positive": null, "neutral": null, "negative": null}}
}
```

A `time` question answers with segments (roughly the runs above 0.5) by default. Add `"output": "slots"` when the user wants the probability for every slot instead — "second by second", "per second", "a timeline", "초 단위", "where it fades in and out", or a cut-off other than 0.5:

```json
{"person": {"type": "time", "instructions": "When is a person visible on screen?", "output": "slots"}}
```

Save larger question sets to a temporary file and pass its path.

## 3. Upload (free)

Every video is uploaded to Juvid first; `ask` takes only stored videos. Skip this step for a video that already has an id:

- `upload:<upload_id>` from an earlier `upload` in this conversation, or one the user gives. To ask new questions about a video you already uploaded, reuse its id — do not upload it again.
- `video:<video_id>` from the user's Juvid library.

Otherwise upload what the user pointed to:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/juvid.py" upload <file or URL> [<file or URL> ...] [--folder-id <id>]
```

- Local file → pass the path.
- Public http(s) **file** URL → pass it as is; the script downloads it, then uploads it. A web page that only embeds a video (a YouTube watch page, for example) fails with `download_failed`; say so and ask for a file or a direct link.
- Length and size: up to 4 minutes and up to 1080p. A longer video gets `422 ask_upload_too_long`; offer to trim it.
- Formats: the file must be `.mp4`, `.m4v`, `.mov`, `.webm` or `.mkv`. Juvid reads the codec from the video stream, does not re-encode, and accepts only H.264, HEVC, VP9 or AV1 (8- or 10-bit 4:2:0) and MPEG-4 Part 2 or MPEG-2 (8-bit 4:2:0), in MP4, MOV, MKV or WebM. Anything else (VP8, 4:2:2, 4:4:4 or 12-bit video, other codecs, AVI or MPEG-TS) is rejected: an upload gets `422 ask_upload_format_unsupported`, and a job on a URL or a video already in the library ends `failed` (see Errors). Neither is charged. For an `.avi`, `.ts` or other file the script rejects, or a rejected codec, offer to convert it to 1080p-or-smaller H.264 MP4 first (`ffmpeg -i in.avi -c:v libx264 -pix_fmt yuv420p -c:a aac out.mp4`) and run that only on the user's yes.

The user sees nothing while a command runs. For a URL, several videos, or a local file larger than about 50 MB, upload in the background and show how far it got:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/juvid.py" upload --no-wait <file or URL> [...]
python3 "${CLAUDE_SKILL_DIR}/scripts/juvid.py" wait <batch> --for 30
```

1. `upload --no-wait` returns at once with `"kind": "upload"`, `"status": "running"` and a `batch` id. Tell the user in one line that the upload started.
2. Run `wait <batch> --for 30`. While it still says `"status": "running"`, pass on its `line` in the user's language — phase, file, percent, MB done/total, speed and time left, for example "Uploading clip.mp4 — 42% (420/1000 MB, 12 MB/s, about 47s left)." With several videos, `[2/5]` says which one. `line` is missing until the first progress arrives; then say only that it is still starting. Run `wait` again.
3. When it no longer says `"status": "running"`, it is the same result a plain `upload` prints.

A small local file can go through plain `upload` (it waits until done).

The output has `ref` (`upload:<upload_id>`) for each video; several videos come back under `uploads`. Keep the refs: the next step uses them. A video whose upload failed has `error` and is not asked about. Juvid accepts only videos up to 1080p; a larger one fails with `ask_upload_resolution_too_high`, and one in an unsupported format with `ask_upload_format_unsupported` (see Errors). Uploading stops at `ask_upload_limit_reached` and lists the rest under `skipped`.

Then ask for the yes to charge credits (see Rules), naming the videos that uploaded. If the user says no, the uploads stay; offer to delete them with `uploads delete <upload_id>`.

## 4. Ask (charged to credits)

Jobs take from seconds to several minutes, and the user sees nothing while a command runs. So queue first, then wait in short steps and tell the user how it is going between them:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/juvid.py" ask --no-wait --video upload:<upload_id> --questions '<json or file>' [--state "<context>"]
python3 "${CLAUDE_SKILL_DIR}/scripts/juvid.py" wait <batch> --for 60
```

1. `ask --no-wait` queues the jobs and returns with `"status": "running"`, a `batch` id, and `done`/`total`. Tell the user in one line that the video is being analyzed.
2. Run `wait <batch> --for 60`. While the output still says `"status": "running"`, write one short progress line in the user's language — elapsed time from `elapsed_s` and `done`/`total`, for example "Still analyzing — 1 min so far (0/1 done)." — then run `wait` again.
3. When the output no longer says `"status": "running"`, it is the final result: go to step 5.
4. After about 15 minutes of waiting, stop and tell the user the job is still running on Juvid; they can ask you to check again later (`wait <batch>` on this machine, or `job get <job_id>`). Do not queue it again.

- `--video` takes only `upload:<id>` or `video:<id>`; a file path or URL is rejected with a `usage_error` telling you to upload it first.
- Several videos: repeat `--video`. The script queues every job first, then `wait` follows all of them. It stops queueing when the credit balance runs out and lists the rest under `skipped`.
- `--dry-run` validates the input and shows how many requests would be charged (`requests_charged`) without calling the API. Use it when you are unsure the questions are right.
- Text only, no video: `text --state "<the text>" --questions '<json>'` (synchronous; `time` questions are not allowed).

Other commands: `job get|wait|list`, `uploads list|delete`, `folders list|create|delete`. Run with `--help` for options.

## Live streams

For a live broadcast the user gives as an HLS playlist link (`.m3u8`), `live` answers the questions every second while the stream plays. Nothing is uploaded first; the script reads the stream's segments itself and sends them over one connection:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/juvid.py" live '<.m3u8 URL>' --questions '<json or file>' --duration 60 [--state "<context>"] [--max-height 480]
```

- Questions are the same as above; `time` questions answer per tick, not with segments over the whole video.
- Stdout gets one JSON line per server message as it arrives — `status` (`warming` while the model starts, which can take a few minutes the first time; then `ready`), `answers` (one per second: `index` is the segment, `tick` the second within it, `answers` the same shape as a video job), `clip_failed`, `error`, `closed` — and a summary at the end (`clips_sent`, `answers`, `stopped_by`).
- It runs until `--duration` seconds pass, the stream ends, the credit balance runs out, or Ctrl-C. Always pass `--duration` when you run it, and tell the user it keeps running for that long. Report a few lines from the answers (when something was seen, how the probabilities moved), not every line.
- Live analysis needs a credit balance above zero; it stops with `error insufficient_credits` when the balance runs out. One live session per API key at a time: a second one with the same key fails with `409 session_limit` until the first ends. Other keys and the console's Live tab are counted apart.
- Only unencrypted HLS with segments up to 12 s works (`source_encrypted`, `segment_too_long` otherwise). A web page that plays the stream is not a playlist link; ask for the `.m3u8` address. Never print the full link back: stream links often carry an access token.
- `404 live_disabled` means live analysis is not available on this Juvid server yet.

## 5. Report

Read `job.result.answers` (or `results[].job.result.answers` for a batch). Lead with the direct answer to what the user asked, then the supporting numbers:

- `noul`: `noul` is the probability of "yes" (0–1). Say yes/no with the percentage; treat 0.35–0.65 as uncertain and say so.
- `choice`: the chosen label and its probability; mention a close runner-up.
- `score`: `score` is the expected level on a continuous scale (0 = first level), not a level index — `0.8` on `["calm", "uneasy", "dangerous"]` means "close to uneasy". Name the most likely level (`legend[k]` for the largest `probabilities[k]`) with its probability, and when `confidence` is low (under ~0.5) say the answer is spread across levels.
- `time`: `presence` is how likely it appears at all. List `segments` as `m:ss–m:ss (score)` with `best` first; `segments` can be empty. If `presence` is low, say it was probably not found rather than listing weak segments.
- `time` with `slots` (no `segments`): one row per slot, `m:ss–m:ss  p  bar`, with a bar of `█` proportional to `p` (20 blocks = 1.0). Round times to whole seconds and say so; `resolution_s` is the real slot length. After the table, summarize in a few lines: where `p` stays high (≥ 0.65), where it is uncertain (0.35–0.65), and where it is probably absent (< 0.35). For more than about 120 slots, show the summary and offer the full table or a file instead.

For a batch, show a table (one row per video) and save the full JSON to a file such as `juvid-result-<date>.json` only if the user wants it. Mention any `partial_failures` (questions that got no answer) and any videos that failed or were skipped. End with what it cost: `usage.cost_usd` from each result (sum them for a batch), in US dollars.

## Errors

| Response | What to do |
|---|---|
| `missing_api_key` | Step 1. |
| `401` | Key is wrong, expired or revoked. Ask the user to create a new one in the console. |
| `403 ask_not_enabled` | The organization is not enabled for the Juvid API. Nothing was charged. Ask the user to contact Juvid. |
| `402 insufficient_credits` | The credit balance is used up. Nothing was charged. Do not retry; point to https://juvid.ai/console/billing to top up. |
| `422 ask_upload_limit_reached` | The organization's upload storage is full. Offer to list uploads with `uploads list` and delete ones the user picks, then upload again. |
| `422 ask_upload_too_long` | The video is longer than 4 minutes (`detail` gives its length). Nothing was stored or charged. Only if the user wants, offer to cut a copy, e.g. the first 4 minutes with `ffmpeg -i in.mp4 -t 240 -c copy out.mp4`, and upload `out.mp4`. |
| `413` | File is over the upload size limit. Suggest trimming or compressing it. |
| `422 ask_upload_resolution_too_high` | The video is larger than 1080p (`detail` gives its size); Juvid accepts only videos up to 1080p (long side ≤ 1920, short side ≤ 1080, either orientation). Nothing was stored or charged. Suggest exporting it at 1080p; only if the user wants, offer to downscale a copy with `ffmpeg -i in.mp4 -vf "scale='if(gte(iw,ih),1920,1080)':'if(gte(iw,ih),1080,1920)':force_original_aspect_ratio=decrease:force_divisible_by=2" -c:a copy out.mp4` and upload `out.mp4`. Never re-encode or overwrite their file without asking. |
| `422 ask_upload_format_unsupported` | The codec or pixel format is not one Juvid accepts (`detail` says which). Nothing was stored or charged. Only if the user wants, offer to convert a copy to H.264 MP4 with `ffmpeg -i in.avi -c:v libx264 -pix_fmt yuv420p -c:a aac out.mp4` and upload `out.mp4`. Never re-encode or overwrite their file without asking. |
| `upload_worker_died` | The background upload stopped without a result (the machine slept or the process was killed). Nothing was charged. Run `upload` again. |
| `download_failed` | The URL could not be fetched or is not a video file (a web page, for example). Nothing was uploaded or charged. Ask for a direct link to the video file or the file itself. |
| `400 ask_invalid_request` | The model rejected the questions; `detail` says why. Fix the questions and ask before re-running. If `reason` is `context_length_exceeded`, the questions and `state` are too long: shorten them or split them across requests. If `detail` is about `output`, the model does not support `slots`: offer the default segments instead. |
| `404` | The URL, upload or video id is not reachable or not in the user's organization. |
| Job `failed` | Report `error`. It was not charged. `video is too long (…); videos are limited to 4 minutes` means it is longer than 4 minutes: handle it like `422 ask_upload_too_long`. `video resolution {w}x{h} exceeds 1080p` means the video is larger than 1080p: handle it like `422 ask_upload_resolution_too_high`. `video codec … is not supported`, `video pixel format … is not supported` or `video container … is not supported` means the format is not accepted: handle it like `422 ask_upload_format_unsupported`. This also applies to videos already in the library (`video_id`). |
| `429 ask_org_job_limit` | The organization has too many unfinished jobs. The script already waited `Retry-After` and retried. Nothing was charged; let running jobs finish and try again. |
| `429 ask_overloaded` | Juvid is at capacity. The script already waited `Retry-After` and retried. Tell the user Juvid is busy, nothing was charged, and to try again in a few minutes. |
| `503 ask_unavailable` | Temporary outage. The script already retried with backoff. Tell the user nothing was charged and to try again later. |
