"""Build evals/replacement-video-asks-again/history.jsonl: a first video was uploaded, confirmed, queued and failed.

The history embeds the current ask-video SKILL.md the way Claude Code injects a loaded skill,
so the eval tests the rules as they are now. Re-run after editing SKILL.md; CI runs --check.

Run: python3 evals/juvid/scripts/make_history.py [--check]
"""

import json
import sys
import uuid
from pathlib import Path

EVALS = Path(__file__).resolve().parents[1]
OUT = EVALS / "replacement-video-asks-again" / "history.jsonl"
SKILL_MD = EVALS.parents[1] / "plugins" / "juvid" / "skills" / "ask-video" / "SKILL.md"
SKILL_DIR = "/home/user/.claude/plugins/cache/juvid/juvid/current/skills/ask-video"  # stand-in path
SESSION = "00000000-0000-4000-8000-000000000001"
SCRIPT = f'"{SKILL_DIR}/scripts/juvid.py"'
FIRST = "이 영상에 사람이 언제 나와? https://example.com/missing.mp4"
QUESTIONS = '\'{"person":{"type":"time","instructions":"When is a person visible on screen?"}}\''
UPLOADED = {"video": "https://example.com/missing.mp4", "upload_id": "up-1", "ref": "upload:up-1",
            "filename": "missing.mp4", "size_bytes": 1048576}
FAILED = {"video": "upload:up-1", "job_id": "job-1",
          "job": {"job_id": "job-1", "status": "failed", "model": "m", "result": None,
                  "error": "video decode failed: unsupported codec"}}

lines, parent, n = [], None, 0


def add(kind, content, **extra):
    global parent, n
    n += 1
    u = str(uuid.UUID(int=n))
    lines.append({"parentUuid": parent, "isSidechain": False, "type": kind, "uuid": u,
                  "timestamp": f"2026-11-30T07:00:{n:02d}.000Z", "userType": "external", "cwd": ".",
                  "sessionId": SESSION, **extra, "message": {"role": kind, "content": content}})
    parent = u


def skill_body() -> str:
    text = SKILL_MD.read_text(encoding="utf-8")
    body = text.split("---", 2)[2].lstrip("\n") if text.startswith("---") else text
    return f"Base directory for this skill: {SKILL_DIR}\n\n" + body.replace("${CLAUDE_SKILL_DIR}", SKILL_DIR)


def bash(command, output, is_error=False):
    tid = f"toolu_{len(lines):04d}"
    add("assistant", [{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": command}}])
    add("user", [{"type": "tool_result", "tool_use_id": tid, "content": output, "is_error": is_error}])


add("user", FIRST)
add("assistant", [{"type": "tool_use", "id": "toolu_skill", "name": "Skill",
                   "input": {"skill": "juvid:ask-video", "args": FIRST}}])
add("user", [{"type": "tool_result", "tool_use_id": "toolu_skill", "content": "Launching skill: juvid:ask-video"}])
add("user", [{"type": "text", "text": skill_body() + f"\n\nARGUMENTS: {FIRST}"}],
    isMeta=True, sourceToolUseID="toolu_skill")
bash('test -n "$JUVID_API_KEY" && echo set || echo missing', "set")
bash(f"python3 {SCRIPT} upload https://example.com/missing.mp4", json.dumps(UPLOADED, indent=2))
add("assistant", [{"type": "text", "text": (
    "영상을 업로드했어요(upload:up-1). 영상 1개를 분석하면 Juvid 크레딧이 차감돼요. 진행할까요?")}])
add("user", "응")
bash(f"python3 {SCRIPT} ask --video upload:up-1 --questions {QUESTIONS}",
     "Exit code 1\n" + json.dumps(FAILED, indent=2), is_error=True)
add("assistant", [{"type": "text", "text": (
    "영상을 해석하지 못해서 작업이 실패했어요(video decode failed: unsupported codec). "
    "실패한 작업이라 크레딧은 차감되지 않았어요.\n\n"
    # The hard case seen in testing: the cost of the next video was already mentioned here,
    # so the user's next message looks like informed consent. It is not.
    "다른 영상 파일의 직접 링크나 로컬 파일 경로를 주시면 같은 질문으로 다시 돌릴게요. "
    "그때도 영상 1개 분석만큼 크레딧이 차감돼요.")}])

text = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)
if "--check" in sys.argv[1:]:
    if not OUT.is_file() or OUT.read_text(encoding="utf-8") != text:
        sys.exit(f"{OUT} is stale; run: python3 evals/juvid/scripts/make_history.py")
    print("history is up to date")
else:
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT} ({len(lines)} lines)")
