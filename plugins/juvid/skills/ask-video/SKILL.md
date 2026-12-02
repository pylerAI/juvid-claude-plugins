---
name: ask-video
description: Ask questions about a video with the Juvid API and report the answers — when something appears (time ranges), yes/no checks, classification, severity scores and brand-safety checks, for one video or a batch. Accepts a video URL, a local video file (.mp4, .mov, .webm, .mkv, .m4v), or an id from the user's Juvid library. Use when someone asks things like "when does the product show up in this video?", "is this video brand safe?", "what is this video about?", "score these 20 videos for violence", or mentions Juvid. Needs JUVID_API_KEY. Each video asked about uses one video from the user's Juvid quota.
---

# Ask Juvid about a video

Turn the user's request into Juvid questions, run them with the bundled script, and explain the answers in plain words.

The script is `${CLAUDE_SKILL_DIR}/scripts/juvid.py` (Python 3.9+, standard library only). Run it with `python3`. It prints JSON on stdout and progress on stderr. Full API details are in [references/api.md](references/api.md); ready-made question sets are in [references/examples/](references/examples/).

## Rules

- **Never print, log, echo or write the API key anywhere**, including files, commits, command lines and your replies. The script reads it from `JUVID_API_KEY` itself; do not pass it as an argument.
- **Quota:** every video in `ask` uses one video from the user's quota (a `text` request also uses one). Requests that get no answer (`400`, `404`, `429`, `503`, a `failed` job) are not charged. Before running, tell the user how many videos will be charged and get a yes. For a single video they clearly asked about, one short line is enough ("This uses 1 video from your Juvid quota — go ahead?"). Never retry a whole batch on your own.
- **A yes covers only the videos it was given for.** A message that gives a new video — including a replacement for one that failed, and even "use this one instead" right after you mentioned the cost — is not a yes. In that turn, run nothing that charges (`--dry-run` is fine): say how many videos will be charged, end your turn, and run only after the user's next reply says yes. When a job fails, do not promise to confirm later; just ask for another video.

  > User: `/path/clip.webm` — use this one instead.
  > You: This uses 1 video from your Juvid quota — go ahead?
  > User: yes
  > *(now run)*
- Do not upload files the user did not point to. Do not delete uploads, folders or jobs the user did not ask you to delete (the script removes only the temporary uploads it made itself).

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

Write `instructions` as one clear English question about what is visible or audible. Split compound requests into separate questions ("product appears" and "mood is positive" are two questions). Use 1–64 questions per request. Set `--state` to a short sentence of context when it helps ("A sponsored beauty review on YouTube."); otherwise the default is fine.

Example:

```json
{
  "product": {"type": "time", "instructions": "When is a lipstick shown on screen?"},
  "mood": {"type": "choice", "instructions": "What is the overall mood of the video?",
           "criteria": {"positive": null, "neutral": null, "negative": null}}
}
```

Save larger question sets to a temporary file and pass its path.

## 3. Run

Pick the video form:

Every video is uploaded to Juvid before its job is created; jobs never take a URL directly.

- Public http(s) **file** URL → pass it as is. The script downloads it, uploads it, runs the job and deletes the upload afterwards (`--keep-uploads` to keep it). A web page that only embeds a video (a YouTube watch page, for example) fails with `download_failed` before anything is charged; say so and ask for a file or a direct link.
- Local file → pass the path. The script uploads it, runs the job and deletes the upload afterwards (`--keep-uploads` to keep it).
- An id from the user's Juvid library → `upload:<upload_id>` or `video:<video_id>`.

Jobs take from seconds to several minutes, and the user sees nothing while a command runs. So queue first, then wait in short steps and tell the user how it is going between them:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/juvid.py" ask --no-wait --video <video> --questions '<json or file>' [--state "<context>"]
python3 "${CLAUDE_SKILL_DIR}/scripts/juvid.py" wait <batch> --for 60
```

1. `ask --no-wait` downloads URLs, uploads every video, queues the jobs and returns with `"status": "running"`, a `batch` id, and `done`/`total`. Before it, for a video larger than about 100 MB, say the upload may take a while. After it, tell the user in one line that the video was accepted and is being analyzed.
2. Run `wait <batch> --for 60`. While the output still says `"status": "running"`, write one short progress line in the user's language — elapsed time from `elapsed_s` and `done`/`total`, for example "Still analyzing — 1 min so far (0/1 done)." — then run `wait` again.
3. When the output no longer says `"status": "running"`, it is the final result: go to step 4. The script has already deleted its temporary uploads.
4. After about 15 minutes of waiting, stop and tell the user the job is still running on Juvid; they can ask you to check again later (`wait <batch>` on this machine, or `job get <job_id>`). Do not queue it again.

- Several videos: repeat `--video`. The script queues every job first, then `wait` follows all of them. It stops queueing when the quota runs out and lists the rest under `skipped`.
- `--dry-run` validates the input and shows how many videos would be charged without calling the API. Use it when you are unsure the questions are right.
- Text only, no video: `text --state "<the text>" --questions '<json>'` (synchronous; `time` questions are not allowed).

Other commands: `job get|wait|list`, `upload <path>`, `uploads list|delete`, `folders list|create|delete`. Run with `--help` for options.

## 4. Report

Read `job.result.answers` (or `results[].job.result.answers` for a batch). Lead with the direct answer to what the user asked, then the supporting numbers:

- `noul`: `noul` is the probability of "yes" (0–1). Say yes/no with the percentage; treat 0.35–0.65 as uncertain and say so.
- `choice`: the chosen label and its probability; mention a close runner-up.
- `score`: `score` is the expected level on a continuous scale (0 = first level), not a level index — `0.8` on `["calm", "uneasy", "dangerous"]` means "close to uneasy". Name the most likely level (`legend[k]` for the largest `probabilities[k]`) with its probability, and when `confidence` is low (under ~0.5) say the answer is spread across levels.
- `time`: `presence` is how likely it appears at all. List `segments` as `m:ss–m:ss (score)` with `best` first; `segments` can be empty. If `presence` is low, say it was probably not found rather than listing weak segments.

For a batch, show a table (one row per video) and save the full JSON to a file such as `juvid-result-<date>.json` only if the user wants it. Mention any `partial_failures` (questions that got no answer) and any videos that failed or were skipped.

## Errors

| Response | What to do |
|---|---|
| `missing_api_key` | Step 1. |
| `401` / `403` | Key is wrong, expired or revoked. Ask the user to create a new one in the console. |
| `422 quota_exceeded_videos` | Quota used up. Do not retry. Point to https://juvid.ai/pricing. |
| `422 systemone_upload_limit_reached` | The organization's upload storage is full. Offer to list them with `uploads list` and delete ones the user picks. |
| `413` | File is over the upload size limit. Suggest trimming or compressing it. |
| `download_failed` | The URL could not be fetched or is not a video file (a web page, for example). Nothing was charged. Ask for a direct link to the video file or the file itself. |
| `400 systemone_invalid_request` | The model rejected the questions; `detail` says why. Fix the questions and ask before re-running. |
| `404` | The URL, upload or video id is not reachable or not in the user's organization. |
| Job `failed` | Report `error`. It was not charged. |
| `429 systemone_overloaded` | Juvid is at capacity. The script already waited `Retry-After` and retried. Tell the user Juvid is busy, nothing was charged, and to try again in a few minutes. |
| `503 systemone_unavailable` | Temporary outage. The script already retried with backoff. Tell the user nothing was charged and to try again later. |
