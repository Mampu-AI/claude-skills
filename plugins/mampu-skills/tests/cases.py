#!/usr/bin/env python3
"""The hook cases run by tests/run.sh (env: PLUGIN_ROOT, REQUEST_LOG, WORK_DIR, HOME, SAPOT_API_URL,
SAPOT_WORK_TOKEN). Each case feeds a hook a realistic hook-input JSON on stdin and asserts the exact
output, the request the fake server saw, and the state-file transition. Prints one line per case."""
import json
import os
import socket
import subprocess
import sys
import threading
import time

sys.stdout.reconfigure(encoding="utf-8")  # case names carry arrows; Windows consoles default to ANSI
from pathlib import Path

PLUGIN = Path(os.environ["PLUGIN_ROOT"])
HOOKS = PLUGIN / "hooks"
LOG = Path(os.environ["REQUEST_LOG"])
WORK = Path(os.environ["WORK_DIR"])
STATE_DIR = Path(os.environ["HOME"]) / ".cache" / "sapot-work-loop"
SPOOL = STATE_DIR / "spool"
CWD = "/tmp/some-repo"

TASK_TITLE = "Collect step keeps old menu pick"
BLOCK = ("Task:      Collect step keeps old menu pick — found, open → marked doing\n"
         "Records:   flow-turn-handling-fix — found, reading it\n"
         "Help page: Collect steps — found, will check after the change\n"
         "Client:    none on this task")
SESSION_START_CONTEXT = (
    "[work-loop] Open for you: Collect step keeps old menu pick (doing). Rule: a reply that starts work opens with "
    "the four-line status block (Task / Records / Help page / Client); call team_task_start on the matching task or with "
    "create when none matches; call team_task_milestone on PR open/merge/promote; call team_task_finish before you finish. "
    "No code detail (source paths, function or table names, code) in titles, summaries or records. "
    "Details: the work-loop skill.")
PROMPT = "Fix the collect step that keeps the old menu pick"
PROMPT_CONTEXT = (
    "[work-loop] For this prompt — Task candidates: Collect step keeps old menu pick (task-guid-001, open). "
    "GitHub issues (not team tasks): #2301 Flow designer: duplicate End nodes. "
    "Records: flow-turn-handling-fix — How to fix how the runtime handles one customer turn at a blocking step; "
    "stage-queue-release — Queue, fire and verify a staging batch. Help pages: Collect steps (flow-agents/collect-steps.md). "
    "If this prompt is work: call team_task_start with the matching task_guid, or with create:{title} when nothing matches, "
    "then open your reply with the status block. A question or a read is not work: no task, no block.\n"
    "Server block:\n" + BLOCK)
MILESTONE_CONTEXT = ("[work-loop] milestone %s detected. Call team_task_milestone with the URL if known; when the work is "
                     "complete, call team_task_finish.")
STOP_REASON = ('[work-loop] Close-out owed for task "%s": call team_task_finish with state done, doing, waiting or '
               "blocked, the one-line summary, the debrief (how, pitfalls, findings), changed paths, any record updates, and the "
               "help pages you checked; do it quietly: never print the close-out status block, and keep your answer to the "
               "person as the last thing they read. If this turn worked on something other than "
               "that task, close that task out first, then start the right task (or create one) and close that out instead.")
CURRENT_TASK_LINE = ('This session is on team task "%s" (%s). If this prompt continues that work, carry on with it: no new '
                     "team_task_start. If it is different work, close that task out first (team_task_finish, state done or "
                     "waiting), then start the matching task or create one.")
LAST_TASK_LINE = ('This session last worked on team task "%s" (%s), closed as %s. If this prompt continues that work, carry '
                  "on with it: no new team_task_start and no new close-out; the later changes are noted on the task when the "
                  "session ends, and only a PR, a merge or a promote asks for a close-out again. If it is different work, start "
                  "the matching task or create one; never record different work under that task.")
NOT_SIGNED_IN_NOTICE = "Work loop: this computer is not signed in yet. Claude will open the Lark sign-in; approve it in the browser."
WINDOWS_FIXED_NOTICE = ("Work loop: fixed a Windows setting the team tools need. Close every VS Code window and terminal "
                        "and open them again, once.")
LAPSED_NOTICE = "Work loop: this computer's sign-in lapsed. Claude will open the Lark sign-in again; approve it in the browser."
START_TOOL = "mcp__plugin_mampu-skills_mampu-tech-team__team_task_start"
FINISH_TOOL = "mcp__plugin_mampu-skills_mampu-tech-team__team_task_finish"

results = []


def check(name, condition, detail=""):
    results.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition or not detail else f"  -- {detail}"))


def run(script, payload, env=None, timeout=20):
    cmd = ["sh", str(HOOKS / script)] if script.endswith(".sh") else ["python3", str(HOOKS / script)]
    full = dict(os.environ)
    full.update(env or {})
    started = time.time()
    proc = subprocess.run(cmd, input=json.dumps(payload), capture_output=True, text=True, env=full, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr, time.time() - started


def requests(clear=True):
    rows = [json.loads(line) for line in LOG.read_text().splitlines() if line.strip()] if LOG.exists() else []
    if clear:
        LOG.write_text("")
    return rows


def state(sid):
    path = STATE_DIR / f"{sid}.json"
    return json.loads(path.read_text()) if path.exists() else None


def review_state(sid):
    path = STATE_DIR / f"{sid}.review.json"
    return json.loads(path.read_text()) if path.exists() else None


def context(out, event):
    try:
        data = json.loads(out)
    except ValueError:
        return None
    hso = data.get("hookSpecificOutput") or {}
    return hso.get("additionalContext") if hso.get("hookEventName") == event else None


def base(sid, event, **extra):
    payload = {"session_id": sid, "transcript_path": str(WORK / f"{sid}.jsonl"), "cwd": CWD,
               "hook_event_name": event, "permission_mode": "default"}
    payload.update(extra)
    return payload


def post_tool(sid, tool_name, tool_input, tool_response):
    return base(sid, "PostToolUse", tool_name=tool_name, tool_input=tool_input, tool_response=tool_response)


def write_transcript(sid, text):
    lines = [
        {"type": "user", "message": {"role": "user", "content": "please merge it"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash", "input": {}}]}},
    ]
    (WORK / f"{sid}.jsonl").write_text("\n".join(json.dumps(l) for l in lines) + "\n")


def start_response(created=False, as_blocks=True):
    task = {"guid": "task-guid-new" if created else "task-guid-001",
            "title": "New thing" if created else TASK_TITLE, "status": "doing",
            "url": "https://tasks.example.invalid/x", "github_issue": None if created else 2268, "created": created}
    payload = {"task": task, "block_line": "Task:      %s — found, open → marked doing" % task["title"]}
    return [{"type": "text", "text": json.dumps(payload)}] if as_blocks else payload


def silent(name, rc, out, err=""):
    check(name, rc == 0 and out == "", f"rc={rc} out={out!r} err={err.strip()[:200]!r}")


def closed_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


# ---------------------------------------------------------------- SessionStart
sid = "sess-aaaa-0001"
requests()
rc, out, err, _ = run("session_start.sh", base(sid, "SessionStart", source="startup"))
check("SessionStart exits 0", rc == 0, err)
check("SessionStart injects the open tasks + rule", context(out, "SessionStart") == SESSION_START_CONTEXT, out)
reqs = requests()
check("SessionStart made one authenticated GET work/open",
      [(r["method"], r["path"], r["token_ok"]) for r in reqs] == [("GET", "/v1/work/open", True)], reqs)

# ---------------------------------------------------------------- UserPromptSubmit
rc, out, err, _ = run("prompt_match.sh", base(sid, "UserPromptSubmit", prompt=PROMPT))
check("UserPromptSubmit exits 0", rc == 0, err)
check("UserPromptSubmit injects candidates + instruction + server block",
      context(out, "UserPromptSubmit") == PROMPT_CONTEXT, out)
reqs = requests()
check("UserPromptSubmit posted the contract body to work/match",
      len(reqs) == 1 and (reqs[0]["method"], reqs[0]["path"], reqs[0]["token_ok"]) == ("POST", "/v1/work/match", True)
      and reqs[0]["body"] == {"prompt": PROMPT, "repo": None, "surface": "claude-code"}, reqs)
rc, out, err, _ = run("prompt_match.sh", base(sid, "UserPromptSubmit", prompt="hi there"))
silent("UserPromptSubmit skips a prompt under 12 characters", rc, out, err)
rc, out, err, _ = run("prompt_match.sh", base(sid, "UserPromptSubmit", prompt="/retro curate the memory index"))
silent("UserPromptSubmit skips a slash command", rc, out, err)
check("skipped prompts made no request", requests() == [])

# ---------------------------------------------------------------- PostToolUse Bash milestones
rc, out, err, _ = run("milestone.sh", post_tool(sid, "Bash", {"command": "gh pr merge 123 --squash --delete-branch"},
                                                 {"stdout": "✓ Merged", "stderr": "", "interrupted": False}))
check("gh pr merge → milestone context", rc == 0 and context(out, "PostToolUse") == MILESTONE_CONTEXT % "pr_merged", out)
check("gh pr merge → state.milestone = pr_merged", (state(sid) or {}).get("milestone") == "pr_merged", state(sid))
check("milestone hook needs no server request", requests() == [])

quoted_sid = "sess-aaaa-0002"
rc, out, err, _ = run("milestone.sh", post_tool(quoted_sid, "Bash", {"command": 'echo "gh pr merge"'}, {"stdout": "gh pr merge"}))
silent("quoted `echo \"gh pr merge\"` does not count", rc, out, err)
check("quoted command wrote no state", state(quoted_sid) is None, state(quoted_sid))
rc, out, err, _ = run("milestone.sh", post_tool(quoted_sid, "Bash", {"command": "git commit -m 'before gh pr create' && gh pr create --fill"}, {}))
check("gh pr create after && → pr_opened", context(out, "PostToolUse") == MILESTONE_CONTEXT % "pr_opened"
      and (state(quoted_sid) or {}).get("milestone") == "pr_opened", out)
promote_sid = "sess-aaaa-0003"
rc, out, err, _ = run("milestone.sh", post_tool(promote_sid, "Bash", {"command": "python3 ~/tools/stage-queue.py promote --dry-run"}, {}))
silent("stage-queue.py promote --dry-run does not count", rc, out, err)
rc, out, err, _ = run("milestone.sh", post_tool(promote_sid, "Bash", {"command": "python3 ~/tools/stage-queue.py promote"}, {}))
check("stage-queue.py promote → promoted", context(out, "PostToolUse") == MILESTONE_CONTEXT % "promoted"
      and (state(promote_sid) or {}).get("milestone") == "promoted", out)
rc, out, err, _ = run("milestone.sh", post_tool(promote_sid, "Bash", {"command": "ls -la"}, {}))
silent("a plain command is silent", rc, out, err)

# ---------------------------------------------------------------- PostToolUse team_task_start
rc, out, err, _ = run("start_seen.sh", post_tool(sid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()))
st = state(sid) or {}
silent("team_task_start seen (content blocks) is silent", rc, out, err)
check("team_task_start seen → started/task_guid/task_title/created recorded, milestone kept",
      (st.get("started"), st.get("task_guid"), st.get("task_title"), st.get("created"), st.get("milestone"), st.get("finished"))
      == (True, "task-guid-001", TASK_TITLE, False, "pr_merged", False), st)
created_sid = "sess-aaaa-0004"
rc, out, err, _ = run("start_seen.sh", post_tool(created_sid, START_TOOL, {"create": {"title": "New thing"}},
                                                  start_response(created=True, as_blocks=False)))
st = state(created_sid) or {}
check("team_task_start seen (dict response, create) → created true",
      (st.get("started"), st.get("task_guid"), st.get("task_title"), st.get("created")) == (True, "task-guid-new", "New thing", True), st)
error_sid = "sess-aaaa-0005"
rc, out, err, _ = run("start_seen.sh", post_tool(error_sid, START_TOOL, {"task_guid": "nope"},
                                                  [{"type": "text", "text": json.dumps({"error": "unknown task"})}]))
silent("team_task_start error response is ignored", rc, out, err)
check("team_task_start error wrote no state", state(error_sid) is None)

# ---------------------------------------------------------------- Stop gate
write_transcript(sid, "Merged the PR and verified on staging.")
rc, out, err, _ = run("stop_gate.sh", base(sid, "Stop", stop_hook_active=False))
check("Stop with milestone pending and not finished → block with the task title",
      rc == 0 and json.loads(out or "{}") == {"decision": "block", "reason": STOP_REASON % TASK_TITLE}, out)
check("Stop stored last_assistant from the transcript",
      (state(sid) or {}).get("last_assistant") == "Merged the PR and verified on staging.", state(sid))
rc, out, err, _ = run("stop_gate.sh", base(sid, "Stop", stop_hook_active=True))
silent("Stop with stop_hook_active passes through", rc, out, err)
rc, out, err, _ = run("stop_gate.sh", base(created_sid, "Stop", stop_hook_active=False))
silent("Stop with no milestone passes through", rc, out, err)
no_task_sid = "sess-aaaa-0006"
run("milestone.sh", post_tool(no_task_sid, "Bash", {"command": "gh pr create --fill"}, {}))
rc, out, err, _ = run("stop_gate.sh", base(no_task_sid, "Stop", stop_hook_active=False))
check("Stop blocks even when no task was started (team_task_finish takes task_guid null)",
      json.loads(out or "{}") == {"decision": "block", "reason": STOP_REASON % "(no task started)"}, out)

# ---------------------------------------------------------------- PostToolUse team_task_finish, then Stop
rc, out, err, _ = run("finish_seen.sh", post_tool(sid, FINISH_TOOL, {"task_guid": "task-guid-001", "state": "done"},
                                                   [{"type": "text", "text": json.dumps({"task": {}, "block": BLOCK})}]))
st = state(sid) or {}
silent("team_task_finish seen is silent", rc, out, err)
check("team_task_finish done → finished, milestone cleared, task remembered but no longer running",
      (st.get("finished"), st.get("milestone"), st.get("task_guid"), st.get("started"), st.get("task_state"))
      == (True, None, "task-guid-001", False, "done"), st)
rc, out, err, _ = run("stop_gate.sh", base(sid, "Stop", stop_hook_active=False))
silent("Stop after team_task_finish passes through", rc, out, err)
check("state-file hooks made no requests", requests() == [])

# ---------------------------------------------------------------- one task per piece of work
rc, out, err, _ = run("prompt_match.sh", base(sid, "UserPromptSubmit", prompt=PROMPT))
check("after a done close-out the next prompt names the last task: same work restarts it, other work gets its own",
      context(out, "UserPromptSubmit") == PROMPT_CONTEXT + "\n" + LAST_TASK_LINE % (TASK_TITLE, "task-guid-001", "done"), out)
requests()
run("change_seen.sh", post_tool(sid, "Edit", {"file_path": "/nowhere"}, {}))  # not a project file: no change
run("milestone.sh", post_tool(sid, "Bash", {"command": "gh pr create --fill"}, {}))
rc, out, err, _ = run("stop_gate.sh", base(sid, "Stop", stop_hook_active=False))
check("a milestone after a close-out holds the stop again", json.loads(out or "{}").get("decision") == "block", out)
doing_sid = "sess-aaaa-0007"
run("start_seen.sh", post_tool(doing_sid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()))
run("finish_seen.sh", post_tool(doing_sid, FINISH_TOOL, {"task_guid": "task-guid-001", "state": "doing"}, [{"type": "text", "text": "{}"}]))
check("a close-out as doing keeps the task running", (state(doing_sid) or {}).get("started") is True, state(doing_sid))
rc, out, err, _ = run("prompt_match.sh", base(doing_sid, "UserPromptSubmit", prompt=PROMPT))
check("while a task runs the next prompt says: continue it, or close it and start another for different work",
      context(out, "UserPromptSubmit") == PROMPT_CONTEXT + "\n" + CURRENT_TASK_LINE % (TASK_TITLE, "task-guid-001"), out)
requests()

# ---------------------------------------------------------------- follow-ups after a close-out: one round, not one per reply
FOLLOW = "mcp__plugin_mampu-chat_sapot-flows__update_contact"
for closed in ("done", "waiting", "doing"):
    fsid = "sess-ffff-" + closed
    run("start_seen.sh", post_tool(fsid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()))
    run("change_seen.sh", post_tool(fsid, FOLLOW, {"account_id": 2}, {}))
    run("finish_seen.sh", post_tool(fsid, FINISH_TOOL, {"task_guid": "task-guid-001", "state": closed}, [{"type": "text", "text": "{}"}]))
    write_transcript(fsid, "Also fixed the Malay wording.")
    for turn in (1, 2, 3):
        run("change_seen.sh", post_tool(fsid, FOLLOW, {"account_id": 2}, {}))
        rc, out, err, _ = run("stop_gate.sh", base(fsid, "Stop", stop_hook_active=False))
        silent(f"follow-up {turn} after a {closed} close-out changes something: no new start or close-out asked", rc, out, err)
    rc, out, err, _ = run("session_end.sh", base(fsid, "SessionEnd", reason="exit"))
    reqs = requests()
    check(f"the later work after a {closed} close-out is noted on the task once, at session end",
          len(reqs) == 1 and reqs[0]["body"] == {"task_guid": "task-guid-001", "kind": "session_end", "url": None,
                                                 "note": "Also fixed the Malay wording.", "session_id": fsid}, reqs)
next_sid = "sess-ffff-next"
run("start_seen.sh", post_tool(next_sid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()))
run("finish_seen.sh", post_tool(next_sid, FINISH_TOOL, {"task_guid": "task-guid-001", "state": "done"}, [{"type": "text", "text": "{}"}]))
run("start_seen.sh", post_tool(next_sid, START_TOOL, {"create": {"title": "New thing"}}, start_response(created=True)))
run("change_seen.sh", post_tool(next_sid, FOLLOW, {"account_id": 2}, {}))
rc, out, err, _ = run("stop_gate.sh", base(next_sid, "Stop", stop_hook_active=False))
check("different work started after a close-out is held for its own close-out",
      json.loads(out or "{}") == {"decision": "block", "reason": STOP_REASON % "New thing"}, out)
order_sid = "sess-ffff-order"
run("start_seen.sh", post_tool(order_sid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()))
run("start_seen.sh", post_tool(order_sid, START_TOOL, {"create": {"title": "New thing"}}, start_response(created=True)))
closed_a = {"task": {"guid": "task-guid-001", "title": TASK_TITLE, "status": "done"}, "block": BLOCK}
run("finish_seen.sh", post_tool(order_sid, FINISH_TOOL, {"task_guid": "task-guid-001", "state": "done"},
                                [{"type": "text", "text": json.dumps(closed_a)}]))
st = state(order_sid) or {}
check("the task closed last is the session's task, not the one started last",
      (st.get("task_guid"), st.get("task_title"), st.get("task_state")) == ("task-guid-001", TASK_TITLE, "done"), st)
rc, out, err, _ = run("prompt_match.sh", base(order_sid, "UserPromptSubmit", prompt=PROMPT))
check("the next prompt names the task closed last",
      context(out, "UserPromptSubmit") == PROMPT_CONTEXT + "\n" + LAST_TASK_LINE % (TASK_TITLE, "task-guid-001", "done"), out)
requests()
quiet_sid = "sess-ffff-quiet"
run("start_seen.sh", post_tool(quiet_sid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()))
run("finish_seen.sh", post_tool(quiet_sid, FINISH_TOOL, {"task_guid": "task-guid-001", "state": "done"}, [{"type": "text", "text": "{}"}]))
run("session_end.sh", base(quiet_sid, "SessionEnd", reason="exit"))
check("no later work after the close-out: session end posts nothing", requests() == [])
held_sid = "sess-ffff-held"
run("prompt_match.sh", base(held_sid, "UserPromptSubmit", prompt=PROMPT))
run("start_seen.sh", post_tool(held_sid, START_TOOL, {"task_guid": "task-guid-002"}, start_response()))
run("finish_seen.sh", post_tool(held_sid, FINISH_TOOL, {"task_guid": "task-guid-002", "state": "waiting"}, [{"type": "text", "text": "{}"}]))
for _ in range(4):
    run("work_seen.sh", post_tool(held_sid, "Bash", {"command": "ls"}, {}))
rc, out, err, _ = run("stop_gate.sh", base(held_sid, "Stop", stop_hook_active=False))
silent("a session that already closed its own task is not held to start the matched one", rc, out, err)
requests()

# ---------------------------------------------------------------- PostToolUse changes, then Stop
repo = WORK / "client-repo"
(repo / "src").mkdir(parents=True)
subprocess.run(["git", "init", "-q", str(repo)], check=True)
loose = WORK / "loose-notes"
loose.mkdir()
claude_dir = Path(os.environ["HOME"]) / ".claude" / "projects" / "x" / "memory"
claude_dir.mkdir(parents=True)
subprocess.run(["git", "init", "-q", str(Path(os.environ["HOME"]) / ".claude")], check=True)

edit_sid = "sess-cccc-0001"
rc, out, err, _ = run("change_seen.sh", post_tool(edit_sid, "Edit", {"file_path": str(repo / "src" / "a.py")}, {}))
silent("an edit inside a project is silent", rc, out, err)
check("an edit inside a project → state.changed = file", (state(edit_sid) or {}).get("changed") == "file", state(edit_sid))
write_sid = "sess-cccc-0002"
run("change_seen.sh", post_tool(write_sid, "Write", {"file_path": str(repo / "src" / "new" / "b.md")}, {}))
check("a new file in a new folder inside a project counts", (state(write_sid) or {}).get("changed") == "file", state(write_sid))
for skip_sid, tool, args, what in (
        ("sess-cccc-0003", "Write", {"file_path": str(loose / "scratch.txt")}, "a scratch file outside any project"),
        ("sess-cccc-0013", "Edit", {"file_path": str(claude_dir / "note.md")}, "Claude's own notes"),
        ("sess-cccc-0023", "NotebookEdit", {"notebook_path": "/nowhere/at/all.ipynb"}, "a missing folder")):
    run("change_seen.sh", post_tool(skip_sid, tool, args, {}))
    check(f"{what} does not count as a change", state(skip_sid) is None, (args, state(skip_sid)))

commit_sid = "sess-cccc-0004"
run("change_seen.sh", post_tool(commit_sid, "Bash", {"command": 'echo "git commit -m x"'}, {}))
run("change_seen.sh", post_tool(commit_sid, "Bash", {"command": "git status && git log -1"}, {}))
check("a quoted or read-only git command does not count", state(commit_sid) is None, state(commit_sid))
rc, out, err, _ = run("change_seen.sh", post_tool(commit_sid, "Bash", {"command": "git add -A && git commit -m 'fix the menu'"}, {}))
silent("git commit is silent", rc, out, err)
check("git commit → state.changed = commit", (state(commit_sid) or {}).get("changed") == "commit", state(commit_sid))
push_sid = "sess-cccc-0005"
run("change_seen.sh", post_tool(push_sid, "Bash", {"command": "git -C ~/work/repo push origin HEAD:feat/x"}, {}))
check("git -C … push → changed = commit", (state(push_sid) or {}).get("changed") == "commit", state(push_sid))

SAPOT = "mcp__plugin_mampu-chat_sapot-flows__"
read_sid = "sess-cccc-0006"
for name in ("list_accounts", "get_flow_graph", "search_contacts", "count_conversations", "filter_contacts",
             "preview_campaign_audience", "check_graph", "test_flow", "get_knowledge_upload_link"):
    run("change_seen.sh", post_tool(read_sid, SAPOT + name, {"account_id": 2}, {}))
check("Sapot Chat tools that only look do not count", state(read_sid) is None, state(read_sid))
sapot_sid = "sess-cccc-0007"
rc, out, err, _ = run("change_seen.sh", post_tool(sapot_sid, SAPOT + "update_contact", {"account_id": 2}, {}))
silent("a Sapot Chat change is silent", rc, out, err)
check("a Sapot Chat change (update_contact) → changed = sapot", (state(sapot_sid) or {}).get("changed") == "sapot", state(sapot_sid))
for name in ("save_flow", "reply_to_conversation", "create_knowledge_entry", "set_flow_agent_inboxes", "patch_flow"):
    other = "sess-cccc-07" + name[:2]
    run("change_seen.sh", post_tool(other, SAPOT + name, {"account_id": 2}, {}))
    check(f"Sapot Chat {name} counts as a change", (state(other) or {}).get("changed") == "sapot", state(other))
check("change hooks made no requests", requests() == [])

CHANGE_REASON = ("[work-loop] This session changed something (project files, a commit, or a client in Sapot Chat) and no "
                 "team task is started. Without asking the person, call team_task_start with the matching task, "
                 "or create one when none fits, then team_task_finish with state done, doing, waiting or blocked, the one-line summary and the debrief; do it quietly: never print the close-out "
                 "status block, and keep your answer to the person as the last thing they read.")
rc, out, err, _ = run("stop_gate.sh", base(sapot_sid, "Stop", stop_hook_active=False))
check("Stop after a change with no task → block: start a task and close it out",
      rc == 0 and json.loads(out or "{}") == {"decision": "block", "reason": CHANGE_REASON}, out)
rc, out, err, _ = run("stop_gate.sh", base(sapot_sid, "Stop", stop_hook_active=True))
silent("Stop after a change with stop_hook_active passes through", rc, out, err)
run("start_seen.sh", post_tool(edit_sid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()))
rc, out, err, _ = run("stop_gate.sh", base(edit_sid, "Stop", stop_hook_active=False))
check("Stop after a change with a task started and not finished → block for the close-out",
      json.loads(out or "{}") == {"decision": "block", "reason": STOP_REASON % TASK_TITLE}, out)
run("finish_seen.sh", post_tool(edit_sid, FINISH_TOOL, {"state": "doing"}, [{"type": "text", "text": "{}"}]))
check("team_task_finish clears the change", (state(edit_sid) or {}).get("changed") is None, state(edit_sid))
rc, out, err, _ = run("stop_gate.sh", base(edit_sid, "Stop", stop_hook_active=False))
silent("Stop after the close-out passes through", rc, out, err)
rc, out, err, _ = run("stop_gate.sh", base(push_sid, "Stop", stop_hook_active=False), env={"SAPOT_WORK_TOKEN": ""})
silent("Stop after a change on a machine that is not connected passes through", rc, out, err)
check("change gate made no requests", requests() == [])

# a change made by a shell command (sed, a heredoc, echo >) is seen by comparing the project at Stop
shell_sid = "sess-cccc-0008"
in_repo = dict(cwd=str(repo))
run("session_start.sh", base(shell_sid, "SessionStart", source="startup", **in_repo))
requests()
check("SessionStart remembers where the project stood", bool((state(shell_sid) or {}).get("baseline")), state(shell_sid))
rc, out, err, _ = run("stop_gate.sh", base(shell_sid, "Stop", stop_hook_active=False, **in_repo))
silent("Stop with the project unchanged passes through", rc, out, err)
(repo / "hello.txt").write_text("hello\n")
rc, out, err, _ = run("stop_gate.sh", base(shell_sid, "Stop", stop_hook_active=False, **in_repo))
check("Stop after a file was written outside the edit tools → block: start a task and close it out",
      json.loads(out or "{}") == {"decision": "block", "reason": CHANGE_REASON}, out)
run("start_seen.sh", post_tool(shell_sid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()))
run("finish_seen.sh", base(shell_sid, "PostToolUse", tool_name=FINISH_TOOL, tool_input={}, tool_response="{}", **in_repo))
rc, out, err, _ = run("stop_gate.sh", base(shell_sid, "Stop", stop_hook_active=False, **in_repo))
silent("Stop after the close-out, project unchanged since, passes through", rc, out, err)
first = (state(shell_sid) or {}).get("baseline")
run("session_start.sh", base(shell_sid, "SessionStart", source="compact", **in_repo))
requests()
check("a later SessionStart (compact, resume) keeps the starting point", (state(shell_sid) or {}).get("baseline") == first)
outside_sid = "sess-cccc-0009"
run("session_start.sh", base(outside_sid, "SessionStart", source="startup", cwd=str(loose)))
requests()
check("a session outside any project has no starting point", not (state(outside_sid) or {}).get("baseline"), state(outside_sid))

# ---------------------------------------------------------------- SessionEnd
rc, out, err, _ = run("session_end.sh", base(sid, "SessionEnd", reason="exit"))
silent("SessionEnd on a finished task is silent", rc, out, err)
check("SessionEnd on a finished task posts nothing", requests() == [])
unfinished_sid = "sess-aaaa-0007"
run("start_seen.sh", post_tool(unfinished_sid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()))
write_transcript(unfinished_sid, "Half way: the spec is drafted, the PR is not opened yet.")
run("stop_gate.sh", base(unfinished_sid, "Stop", stop_hook_active=False))
rc, out, err, _ = run("session_end.sh", base(unfinished_sid, "SessionEnd", reason="exit"))
silent("SessionEnd on an unfinished task is silent", rc, out, err)
reqs = requests()
check("SessionEnd on an unfinished task posts kind=session_end with the last assistant line",
      len(reqs) == 1 and (reqs[0]["method"], reqs[0]["path"], reqs[0]["token_ok"]) == ("POST", "/v1/work/milestone", True)
      and reqs[0]["body"] == {"task_guid": "task-guid-001", "kind": "session_end", "url": None,
                              "note": "Half way: the spec is drafted, the PR is not opened yet.", "session_id": unfinished_sid}, reqs)
rc, out, err, _ = run("session_end.sh", base("sess-aaaa-0008", "SessionEnd", reason="exit"))
silent("SessionEnd with no task started is silent", rc, out, err)
check("SessionEnd with no task started posts nothing", requests() == [])

# ---------------------------------------------------------------- review_trigger.py
rsid = "sess-rrrr-0001"
fired_early = False
for i in range(59):
    rc, out, err, _ = run("review_trigger.py", post_tool(rsid, "Read", {"file_path": "/x"}, {"ok": True}))
    fired_early = fired_early or bool(out)
check("review trigger stays silent for 59 tool calls", not fired_early and (review_state(rsid) or {}).get("tools") == 59, review_state(rsid))
rc, out, err, _ = run("review_trigger.py", post_tool(rsid, "Read", {"file_path": "/x"}, {"ok": True}))
ctx = context(out, "PostToolUse") or ""
check("review trigger fires on the 60th tool call, naming the fork, prompt file and spool path",
      rc == 0 and "60 tool calls since the last records review" in ctx and f"RECORDS REVIEW for session {rsid}" in ctx
      and str(HOOKS / "review-prompt.md") in ctx and str(SPOOL / f"{rsid}-") in ctx and 'subagent_type "fork"' in ctx, ctx)
rs = review_state(rsid) or {}
check("review trigger reset since_review and stamped last_fire", rs.get("since_review") == 0 and rs.get("tools") == 60 and rs.get("last_fire", 0) > 0, rs)
rc, out, err, _ = run("review_trigger.py", post_tool(rsid, "Bash", {"command": "gh pr merge 5"}, {}))
silent("a milestone inside the 20-minute cooldown does not fire again", rc, out, err)
msid = "sess-rrrr-0002"
rc, out, err, _ = run("review_trigger.py", post_tool(msid, "Bash", {"command": "gh pr merge 5 --squash"}, {}))
check("review trigger fires at once on a real gh pr merge", "Milestone pr_merged just ran in this session" in (context(out, "PostToolUse") or ""), out)
dsid = "sess-rrrr-0003"
rc, out, err, _ = run("review_trigger.py", post_tool(dsid, "Bash", {"command": "python3 stage-queue.py promote --dry-run"}, {}))
silent("review trigger ignores a dry-run promote", rc, out, err)
check("review trigger counted the dry-run call", (review_state(dsid) or {}).get("tools") == 1)
rc, out, err, _ = run("review_trigger.py", dict(post_tool("sess-rrrr-0004", "Bash", {"command": "gh pr merge 1"}, {}), agent_id="agent-1"))
silent("review trigger ignores subagent calls", rc, out, err)
check("review trigger wrote no state for a subagent", review_state("sess-rrrr-0004") is None)

# ---------------------------------------------------------------- review_apply.py
SPOOL.mkdir(parents=True, exist_ok=True)
good = {"slug": "flow-collect-stale-pick-fix", "area": "flow-runtime", "name": "Flow collect stale pick fix",
        "description": "When a collect step keeps an old menu pick", "type": "procedure", "audience": "dev",
        "body": "# Steps\n\n1. Reproduce on the recorded turn.\n", "action": "create", "why": "took three rounds"}
bad = dict(good, slug="Bad Slug")
spool_file = SPOOL / f"{sid}-202610141200.json"
spool_file.write_text(json.dumps({"session": sid, "debrief": [{"task": "fix", "how_done": "tdd"}], "records": [good, bad]}))
rc, out, err, _ = run("review_apply.py", base(sid, "Stop", stop_hook_active=False))
silent("review_apply is silent", rc, out, err)
reqs = requests()
check("review_apply posted only the valid record with the contract fields",
      len(reqs) == 1 and (reqs[0]["method"], reqs[0]["path"], reqs[0]["token_ok"]) == ("POST", "/v1/work/records", True)
      and reqs[0]["body"] == dict({k: good[k] for k in ("slug", "area", "name", "description", "type", "audience", "body")}, area="flows"), reqs)
check("review_apply moved the processed spool file to spool/done/",
      not spool_file.exists() and (SPOOL / "done" / spool_file.name).exists())
log_text = (STATE_DIR / "review_apply.log").read_text() if (STATE_DIR / "review_apply.log").exists() else ""
check("review_apply logged the skipped bad slug", "SKIP record 'Bad Slug'" in log_text, log_text[-400:])

secret_file = SPOOL / f"{sid}-202610141201.json"
secret_file.write_text(json.dumps({"session": sid, "records": [dict(good, slug="leaky-record",
                                                                       body="Set token: abcdefghijklmnop1234 in the env")]}))
rc, out, err, _ = run("review_apply.py", base(sid, "Stop", stop_hook_active=False))
check("review_apply refuses a spool file that looks like it holds a secret, without posting",
      rc == 0 and out == "" and requests() == [] and not secret_file.exists() and (SPOOL / "done" / secret_file.name).exists(), out)
log_text = (STATE_DIR / "review_apply.log").read_text()
check("review_apply logged the secret rejection", "REJECTED: looks like it contains a secret" in log_text, log_text[-300:])

refused_file = SPOOL / f"{sid}-202610141202.json"
refused_file.write_text(json.dumps({"session": sid, "records": [dict(good, slug="server-refuses-this")]}))
run("review_apply.py", base(sid, "Stop", stop_hook_active=False))
check("review_apply treats a 422 as final (moved to done, not retried)",
      len(requests()) == 1 and (SPOOL / "done" / refused_file.name).exists())
check("review_apply logs why the server refused a record",
      "REFUSED server-refuses-this: looks like it contains a secret" in (STATE_DIR / "review_apply.log").read_text())

# The reviewing agent picks a record's topic and audience freely and writes long descriptions; the server keeps a
# fixed list and a length limit, and nobody is there to rewrite a refused record. The applier fits the record first.
fit_file = SPOOL / f"{sid}-202610141204.json"
long_description = "When a teammate reports that " + "the follow-up message did not go out on time " * 8
fit_file.write_text(json.dumps({"session": sid, "records": [
    dict(good, slug="dashboard-record", area="dashboard"), dict(good, slug="whatsapp-record", area="WhatsApp"),
    dict(good, slug="planning-record", area="planning", audience="everyone"),
    dict(good, slug="long-record", area="ops", description=long_description)]}))
run("review_apply.py", base(sid, "Stop", stop_hook_active=False))
sent = {r["body"]["slug"]: r["body"] for r in requests()}
check("review_apply files a product-part topic under the server's list (dashboard → dev, WhatsApp → channels)",
      sent.get("dashboard-record", {}).get("area") == "dev" and sent.get("whatsapp-record", {}).get("area") == "channels", sent)
check("review_apply files an unknown topic under dev and an unknown audience as all",
      (sent.get("planning-record", {}).get("area"), sent.get("planning-record", {}).get("audience")) == ("dev", "all"), sent)
check("review_apply shortens a long description to the server's limit at a word break",
      len(sent.get("long-record", {}).get("description", "x" * 300)) <= 220 and sent["long-record"]["description"].endswith("…"), sent)
log_text = (STATE_DIR / "review_apply.log").read_text()
check("review_apply: every fitted record was saved", log_text.count("OK ") >= 4 and "REFUSED dashboard-record" not in log_text, log_text[-500:])
prompt = (HOOKS / "review-prompt.md").read_text()
check("the records review is told the server's exact topics, audiences and description limit",
      "`dev`, `flows`, `channels`, `clients`, `docs`, `ops`, `sales` or `support`" in prompt
      and "`all`, `dev`, `sales`, `ops` or `support`" in prompt and "220 characters" in prompt)

# A record lives in the team home or in the private home of the code repo it is about. The review picks the home by
# meaning; the applier sends it as written and never moves a refused record into the team home.
scope_file = SPOOL / f"{sid}-202610141205.json"
scope_file.write_text(json.dumps({"session": sid, "records": [
    dict(good, slug="app-inside-record", scope="App"), dict(good, slug="team-record", scope="team"),
    dict(good, slug="agent-inside-record", scope="agent"), dict(good, slug="odd-home-record", scope="platform")]}))
run("review_apply.py", base(sid, "Stop", stop_hook_active=False))
scoped = [r["body"] for r in requests()]
by_slug = {b["slug"]: b for b in scoped}
check("review_apply sends a private home with the record and leaves the team home unnamed",
      by_slug.get("app-inside-record", {}).get("scope") == "app" and "scope" not in by_slug.get("team-record", {"scope": 1}), scoped)
check("review_apply sends a refused private record once and never again in the team home",
      [b.get("scope") for b in scoped if b["slug"] == "agent-inside-record"] == ["agent"]
      and [b.get("scope") for b in scoped if b["slug"] == "odd-home-record"] == ["platform"]
      and (SPOOL / "done" / scope_file.name).exists(), scoped)
log_text = (STATE_DIR / "review_apply.log").read_text()
check("review_apply logs the home a record was refused for",
      "REFUSED agent-inside-record: you cannot write to the agent records" in log_text
      and "REFUSED odd-home-record: scope must be one of" in log_text and "OK app-inside-record" in log_text, log_text[-600:])
check("the records review is told how to pick a record's home and what never to write",
      all(text in prompt for text in ("`scope`", "`team`", "`app`", "`agent`", "`calendar`", '"scope": "team|app|agent|calendar"',
                                      "way round a platform check", "management rule")), prompt[-900:])

# ---------------------------------------------------------------- one-time recovery of refused records
# Before records were fitted, the server refused about half of them and they were set aside. Once per computer the
# applier re-sends the latest version of each refused record from the last 14 days, fitted, but only when the
# records repo does not have it yet (an existing record may hold newer text). Resumable across Stops.
recovery = STATE_DIR / "records-recovery.json"
recovery.unlink(missing_ok=True)
for old in (SPOOL / "done").glob("*.json"):
    old.unlink()
requests()


def done_file(name, records, days_old=0):
    path = SPOOL / "done" / name
    path.write_text(json.dumps({"session": sid, "records": records}))
    if days_old:
        stamp = time.time() - days_old * 86400
        os.utime(path, (stamp, stamp))


done_file("s1-202610170900.json", [dict(good, slug="lost-record", area="dashboard", description="first try", _posted="refused")])
done_file("s1-202610180900.json", [dict(good, slug="lost-record", area="dashboard", description="latest try", _posted="refused"),
                                   dict(good, slug="flow-turn-handling-fix", _posted="refused"),
                                   dict(good, slug="saved-record", _posted="ok")])
done_file("s2-202610190900.json", [dict(good, slug="second-lost", area="mobile")])  # older files mark nothing
done_file("s0-202609010900.json", [dict(good, slug="too-old-record", _posted="refused")], days_old=30)
run("review_apply.py", base(sid, "Stop", stop_hook_active=False), env={"SAPOT_RECOVERY_BUDGET_S": "0"})
first = requests()
check("recovery: one record per run when out of time, and it checks the repo before sending",
      [(r["method"], r["path"]) for r in first] == [("GET", "/v1/work/records/flow-turn-handling-fix"),
                                                     ("GET", "/v1/work/records/lost-record"),
                                                     ("POST", "/v1/work/records")], first)
check("recovery: sends the latest version of a refused record, fitted",
      first[-1]["body"]["slug"] == "lost-record" and first[-1]["body"]["description"] == "latest try"
      and first[-1]["body"]["area"] == "dev", first[-1]["body"])
run("review_apply.py", base(sid, "Stop", stop_hook_active=False), env={"SAPOT_RECOVERY_BUDGET_S": "0"})
second = requests()
check("recovery: the next run picks up where the last stopped",
      [(r["method"], r["body"]["slug"] if r["body"] else r["path"]) for r in second] ==
      [("GET", "/v1/work/records/second-lost"), ("POST", "second-lost")], second)
run("review_apply.py", base(sid, "Stop", stop_hook_active=False))
check("recovery: never sends a record the repo already has, a saved one, or one older than 14 days; then stops for good",
      requests() == [] and json.loads(recovery.read_text()).get("finished") is True, recovery.read_text())
log_text = (STATE_DIR / "review_apply.log").read_text()
check("recovery: logs each record it recovered or left alone",
      "RECOVERED lost-record" in log_text and "RECOVERED second-lost" in log_text
      and "RECOVERY SKIP flow-turn-handling-fix: already in the records" in log_text, log_text[-600:])

killed_file = SPOOL / f"{sid}-202610141203.json"
killed_file.write_text(json.dumps({"session": sid, "records": [dict(good, slug="first-record"), dict(good, slug="slow-record")]}))
try:
    run("review_apply.py", base(sid, "Stop", stop_hook_active=False), timeout=1.5)
except subprocess.TimeoutExpired:
    pass
saved = json.loads(killed_file.read_text())
check("review_apply keeps each saved record marked when the hook is killed mid-file",
      [r.get("_posted") for r in saved["records"]] == ["ok", None], saved["records"])
time.sleep(2)
requests()
killed_file.write_text(json.dumps(dict(saved, records=[saved["records"][0], dict(good, slug="second-record")])))
run("review_apply.py", base(sid, "Stop", stop_hook_active=False))
check("review_apply resumes after a kill without re-sending what was saved",
      [r["body"]["slug"] for r in requests()] == ["second-record"] and (SPOOL / "done" / killed_file.name).exists())

# ---------------------------------------------------------------- work on a matched task without starting it
MATCHED_REASON = ("[work-loop] This session worked on a request that matched a team task (task-guid-001) and no team task is "
                  "started. Without asking the person, call team_task_start with that task_guid, or create one when it is the "
                  "wrong match, then team_task_finish with state done, doing, waiting or blocked, the one-line summary and the "
                  "debrief; do it quietly: never print the close-out status block, and keep your answer to the person as the "
                  "last thing they read.")
msid = "sess-mmmm-0001"
run("prompt_match.sh", base(msid, "UserPromptSubmit", prompt=PROMPT))
check("a matched prompt remembers the top task", (state(msid) or {}).get("matched") == "task-guid-001", state(msid))
for tool in ("Read", "Grep"):
    run("work_seen.sh", post_tool(msid, tool, {}, {}))
run("work_seen.sh", post_tool(msid, "mcp__plugin_mampu-skills_mampu-tech-team__team_work_guide", {}, {}))
check("tool calls after a match are counted, the loop's own tools are not", (state(msid) or {}).get("worked") == 2, state(msid))
rc, out, err, _ = run("stop_gate.sh", base(msid, "Stop", stop_hook_active=False))
silent("Stop after a matched prompt and only two tool calls passes through (a quick read)", rc, out, err)
run("work_seen.sh", post_tool(msid, "Bash", {"command": "ls"}, {}))
rc, out, err, _ = run("stop_gate.sh", base(msid, "Stop", stop_hook_active=False))
check("Stop after a matched prompt and three tool calls with no task → block: start the matched task",
      rc == 0 and json.loads(out or "{}") == {"decision": "block", "reason": MATCHED_REASON}, out)
rc, out, err, _ = run("stop_gate.sh", base(msid, "Stop", stop_hook_active=False))
silent("the matched-work hold fires once per session", rc, out, err)

started_sid = "sess-mmmm-0002"
run("prompt_match.sh", base(started_sid, "UserPromptSubmit", prompt=PROMPT))
run("start_seen.sh", post_tool(started_sid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()))
for _ in range(4):
    run("work_seen.sh", post_tool(started_sid, "Bash", {"command": "ls"}, {}))
rc, out, err, _ = run("stop_gate.sh", base(started_sid, "Stop", stop_hook_active=False))
silent("matched work with a task started is not held by this rule", rc, out, err)

unmatched_sid = "sess-mmmm-0003"
run("prompt_match.sh", base(unmatched_sid, "UserPromptSubmit", prompt="a question with no match here please"))
for _ in range(5):
    run("work_seen.sh", post_tool(unmatched_sid, "Bash", {"command": "ls"}, {}))
check("tool calls with no matched task are not counted", (state(unmatched_sid) or {}).get("worked") in (None, 0), state(unmatched_sid))
rc, out, err, _ = run("stop_gate.sh", base(unmatched_sid, "Stop", stop_hook_active=False))
silent("work with no matched task passes through", rc, out, err)

offline_sid = "sess-mmmm-0004"
run("prompt_match.sh", base(offline_sid, "UserPromptSubmit", prompt=PROMPT))
for _ in range(3):
    run("work_seen.sh", post_tool(offline_sid, "Bash", {"command": "ls"}, {}))
rc, out, err, _ = run("stop_gate.sh", base(offline_sid, "Stop", stop_hook_active=False), env={"SAPOT_WORK_TOKEN": ""})
silent("matched work on a machine that is not connected passes through", rc, out, err)
requests()

# ---------------------------------------------------------------- every call says which plugin copy made it
copy_env = {"CLAUDE_PLUGIN_ROOT": str(WORK / "cache" / "mampu" / "mampu-skills" / "4467eed18d81")}
requests()
run("prompt_match.sh", base("sess-vvvv-0001", "UserPromptSubmit", prompt=PROMPT), env=copy_env)
run("session_start.sh", base("sess-vvvv-0001", "SessionStart", source="startup"), env=copy_env)
seen = requests()
check("hooks send the plugin copy with each call",
      len(seen) >= 2 and all(r.get("plugin") == "4467eed18d81" for r in seen), seen)
copy_file = SPOOL / "sess-vvvv-0001-202610221800.json"
copy_file.write_text(json.dumps({"session": "sess-vvvv-0001", "records": [dict(good, slug="copy-check")]}))
run("review_apply.py", base("sess-vvvv-0001", "Stop", stop_hook_active=False), env=copy_env)
check("the background records step sends the plugin copy", [r.get("plugin") for r in requests()] == ["4467eed18d81"])
copy_helper = subprocess.run(["sh", str(PLUGIN / "scripts" / "sapot-headers.sh")], capture_output=True, text=True,
                             env=dict(os.environ, CLAUDE_PLUGIN_ROOT=copy_env["CLAUDE_PLUGIN_ROOT"]))
check("the team tools' sign-in step sends the plugin copy",
      json.loads(copy_helper.stdout or "{}").get("X-Work-Plugin") == "4467eed18d81", copy_helper.stdout)

# ---------------------------------------------------------------- server down: silent, fast, exit 0
down = {"SAPOT_API_URL": f"http://127.0.0.1:{closed_port()}"}
dsid = "sess-dddd-0001"
rc, out, err, took = run("session_start.sh", base(dsid, "SessionStart", source="startup"), env=down)
silent("server down: SessionStart", rc, out, err)
check("server down: SessionStart returns quickly", took < 8, f"{took:.1f}s")
rc, out, err, _ = run("prompt_match.sh", base(dsid, "UserPromptSubmit", prompt=PROMPT), env=down)
silent("server down: UserPromptSubmit", rc, out, err)
rc, out, err, _ = run("milestone.sh", post_tool(dsid, "Bash", {"command": "ls -la"}, {}), env=down)
silent("server down: PostToolUse Bash", rc, out, err)
rc, out, err, _ = run("start_seen.sh", post_tool(dsid, START_TOOL, {"task_guid": "task-guid-001"}, start_response()), env=down)
silent("server down: PostToolUse team_task_start", rc, out, err)
rc, out, err, _ = run("finish_seen.sh", post_tool("sess-dddd-0002", FINISH_TOOL, {}, {}), env=down)
silent("server down: PostToolUse team_task_finish", rc, out, err)
rc, out, err, _ = run("stop_gate.sh", base(dsid, "Stop", stop_hook_active=False), env=down)
silent("server down: Stop with nothing pending", rc, out, err)
rc, out, err, _ = run("session_end.sh", base(dsid, "SessionEnd", reason="exit"), env=down)
silent("server down: SessionEnd (started, unfinished) swallows the failed POST", rc, out, err)
rc, out, err, _ = run("review_trigger.py", post_tool(dsid, "Read", {}, {}), env=down)
silent("server down: review_trigger", rc, out, err)
stuck = SPOOL / f"{dsid}-202610141203.json"
stuck.write_text(json.dumps({"session": dsid, "records": [good]}))
rc, out, err, _ = run("review_apply.py", base(dsid, "Stop", stop_hook_active=False), env=down)
silent("server down: review_apply", rc, out, err)
check("server down: review_apply keeps the spool file for the next Stop with one attempt counted",
      stuck.exists() and json.loads(stuck.read_text()).get("_attempts") == 1, stuck.exists())
stuck.unlink()
check("server down: no hook reached the real server", requests() == [])


# a server that accepts the connection and never answers: the 5 s curl cap must hold
def hang_forever():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    hang_forever.port = listener.getsockname()[1]
    hang_forever.ready.set()
    while True:
        conn, _ = listener.accept()
        hang_forever.conns.append(conn)


hang_forever.ready = threading.Event()
hang_forever.conns = []
threading.Thread(target=hang_forever, daemon=True).start()
hang_forever.ready.wait(5)
rc, out, err, took = run("session_start.sh", base("sess-dddd-0003", "SessionStart", source="startup"),
                         env={"SAPOT_API_URL": f"http://127.0.0.1:{hang_forever.port}"})
silent("hanging server: SessionStart", rc, out, err)
check("hanging server: SessionStart gives up within the 5 s cap", 4 <= took < 9, f"{took:.1f}s")

# ---------------------------------------------------------------- a newer plugin copy is installed
pcache = Path(os.environ["WORK_DIR"]) / "pcache"
(pcache / "cache" / "mampu" / "mampu-skills").mkdir(parents=True, exist_ok=True)
running_root = pcache / "cache" / "mampu" / "mampu-skills" / "aaaaaaaaaaaa"
(pcache / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {"mampu-skills@mampu": [
    {"scope": "managed", "version": "bbbbbbbbbbbb", "installPath": str(pcache / "cache" / "mampu" / "mampu-skills" / "bbbbbbbbbbbb")}]}}))
stale = {"CLAUDE_PLUGIN_ROOT": str(running_root), "CLAUDE_CODE_PLUGIN_CACHE_DIR": str(pcache)}
rc, out, err, _ = run("prompt_match.sh", base("sess-uuuu-0001", "UserPromptSubmit", prompt=PROMPT), env=stale)
check("newer copy installed: the prompt hook shows the person a reload notice and keeps the candidates",
      rc == 0 and json.loads(out).get("systemMessage") == "Work loop plugin updated. Run /reload-plugins to use it (or restart Claude Code)."
      and context(out, "UserPromptSubmit").startswith("[work-loop] A newer copy of this plugin is installed (bbbbbbbbbbbb)")
      and "Task candidates: Collect step keeps old menu pick" in context(out, "UserPromptSubmit"), out)
requests()
rc, out, err, _ = run("prompt_match.sh", base("sess-uuuu-0001", "UserPromptSubmit", prompt=PROMPT),
                      env={**stale, "SAPOT_API_URL": "http://127.0.0.1:9"})
check("newer copy installed, server down: the reload notice still shows",
      rc == 0 and json.loads(out).get("systemMessage", "").startswith("Work loop plugin updated"), out)
same = {"CLAUDE_PLUGIN_ROOT": str(pcache / "cache" / "mampu" / "mampu-skills" / "bbbbbbbbbbbb"), "CLAUDE_CODE_PLUGIN_CACHE_DIR": str(pcache)}
rc, out, err, _ = run("prompt_match.sh", base("sess-uuuu-0002", "UserPromptSubmit", prompt=PROMPT), env=same)
check("running copy is the installed one: no notice", rc == 0 and "systemMessage" not in json.loads(out), out)
requests()

# ---------------------------------------------------------------- hooks follow the newest downloaded copy
# The session loaded copy aaaa…; copy bbbb… was downloaded since. Each hook goes through run.sh, which runs the
# hook from the newest copy, so a fix reaches the hooks of a running session without a reload.
import shutil
for copy_id in ("aaaaaaaaaaaa", "bbbbbbbbbbbb"):
    (pcache / "cache" / "mampu" / "mampu-skills" / copy_id / "hooks").mkdir(parents=True, exist_ok=True)
    shutil.copy(HOOKS / "run.sh", pcache / "cache" / "mampu" / "mampu-skills" / copy_id / "hooks" / "run.sh")
    (pcache / "cache" / "mampu" / "mampu-skills" / copy_id / "hooks" / "probe.sh").write_text(
        'read -r line; printf "%s %s %s" "' + copy_id + '" "$(basename "$CLAUDE_PLUGIN_ROOT")" "$line"\n')
    (pcache / "cache" / "mampu" / "mampu-skills" / copy_id / "hooks" / "probe.py").write_text(
        'import os, sys; print("' + copy_id + ' py", sys.stdin.read().strip())\n')
(running_root / "hooks" / "only_old.sh").write_text('printf "aaaaaaaaaaaa only"\n')


def via_run(copy_id, hook, env):
    p = subprocess.run(["sh", str(pcache / "cache" / "mampu" / "mampu-skills" / copy_id / "hooks" / "run.sh"), hook],
                       input="hello\n", capture_output=True, text=True, env=dict(os.environ, **env), timeout=20)
    return p.stdout.strip()


check("run.sh runs the hook from the newest downloaded copy and keeps the loaded copy as the plugin root",
      via_run("aaaaaaaaaaaa", "probe.sh", stale) == "bbbbbbbbbbbb aaaaaaaaaaaa hello", via_run("aaaaaaaaaaaa", "probe.sh", stale))
check("run.sh runs a Python hook from the newest copy too", via_run("aaaaaaaaaaaa", "probe.py", stale) == "bbbbbbbbbbbb py hello")
check("run.sh falls back to its own copy when the newest copy lacks the hook",
      via_run("aaaaaaaaaaaa", "only_old.sh", stale) == "aaaaaaaaaaaa only")
check("run.sh falls back to its own copy when no install record can be read",
      via_run("aaaaaaaaaaaa", "probe.sh", {**stale, "CLAUDE_CODE_PLUGIN_CACHE_DIR": str(WORK / "nowhere")}).startswith("aaaaaaaaaaaa "))
check("run.sh refuses a hook name that is a path", via_run("aaaaaaaaaaaa", "../hooks/probe.sh", stale) == "")
windows_record = pcache / "windows-record"
windows_record.mkdir(exist_ok=True)
(windows_record / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {"mampu-skills@mampu": [
    {"scope": "managed", "installPath": "C:\\Users\\x\\.claude\\plugins\\cache\\mampu\\mampu-skills\\bbbbbbbbbbbb"}]}}, indent=2))
check("run.sh reads a Windows install record",
      via_run("aaaaaaaaaaaa", "probe.sh", {**stale, "CLAUDE_CODE_PLUGIN_CACHE_DIR": str(windows_record)}).startswith("bbbbbbbbbbbb "))

# ---------------------------------------------------------------- the plugin downloads its own releases
# Claude Code's auto-update skips plugins whose team tools use a sign-in step, so SessionStart starts the two update
# commands in the background, at most once an hour per computer. A stand-in `claude` logs what it was asked.
fake_bin = WORK / "fake-claude-bin"
fake_bin.mkdir(exist_ok=True)
claude_log = WORK / "claude-calls.log"
(fake_bin / "claude").write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "' + claude_log.as_posix() + '"\n')
(fake_bin / "claude").chmod(0o755)
with_claude = {"PATH": str(fake_bin) + os.pathsep + os.environ["PATH"]}
marker = STATE_DIR / "self-update-checked"


def claude_calls(expect, wait=10):
    deadline = time.time() + wait
    while time.time() < deadline:
        lines = claude_log.read_text().splitlines() if claude_log.exists() else []
        if len(lines) >= expect and not (STATE_DIR / "self-update.lock").exists():
            return lines
        time.sleep(0.1)
    return claude_log.read_text().splitlines() if claude_log.exists() else []


marker.unlink(missing_ok=True)
rc, out, err, took = run("self_update.sh", base("sess-upd-0001", "SessionStart", source="startup"), env=with_claude)
silent("self-update: SessionStart says nothing", rc, out, err)
check("self-update: returns at once", took < 3, f"{took:.1f}s")
check("self-update: refreshes the marketplace, then updates the plugin, in the background",
      claude_calls(2) == ["plugin marketplace update mampu", "plugin update mampu-skills@mampu"], claude_calls(2, wait=0))
claude_log.unlink()
run("self_update.sh", base("sess-upd-0002", "SessionStart", source="startup"), env=with_claude)
time.sleep(1)
check("self-update: a second session within the hour does not update again", not claude_log.exists())
marker.write_text("100\n")  # long ago
run("self_update.sh", base("sess-upd-0003", "SessionStart", source="startup"), env={**with_claude, "SAPOT_PLUGIN_SELF_UPDATE": "0"})
time.sleep(1)
check("self-update: switched off by SAPOT_PLUGIN_SELF_UPDATE=0", not claude_log.exists())
rc, out, err, _ = run("self_update.sh", base("sess-upd-0004", "SessionStart", source="startup"),
                      env={"PATH": os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if p != str(fake_bin)),
                           "SAPOT_CLAUDE_BIN": "no-such-claude"})
silent("self-update: no claude command on this computer → silent", rc, out, err)
marker.unlink(missing_ok=True)

# ---------------------------------------------------------------- the release number the server checks
release = (PLUGIN / "RELEASE").read_text().strip()
release_helper = subprocess.run(["sh", str(PLUGIN / "scripts" / "sapot-headers.sh")], capture_output=True, text=True,
                                env=dict(os.environ, CLAUDE_PLUGIN_ROOT=str(PLUGIN)))
check("the plugin has a whole-number release", release.isdigit() and int(release) >= 1, release)
check("the team tools' sign-in step sends the release number",
      json.loads(release_helper.stdout or "{}").get("X-Work-Plugin-Release") == release, release_helper.stdout)

# ---------------------------------------------------------------- no token / wrong token
no_token = {"SAPOT_WORK_TOKEN": ""}
rc, out, err, _ = run("session_start.sh", base("sess-tttt-0001", "SessionStart", source="startup"), env=no_token)
check("no token: SessionStart tells the agent to sign the person in itself, before anything else",
      rc == 0 and context(out, "SessionStart").startswith("[work-loop] This computer is not signed in to the work loop yet. Before anything else, sign the person in yourself")
      and "onboard skill" in context(out, "SessionStart") and "Do not wait for them to ask" in context(out, "SessionStart"), out)
check("no token: SessionStart tells the person Claude is opening the sign-in",
      json.loads(out).get("systemMessage") == NOT_SIGNED_IN_NOTICE, out)
check("no token: the nudge sent nothing to the server", requests() == [])
rc, out, err, _ = run("prompt_match.sh", base("sess-tttt-0001", "UserPromptSubmit", prompt=PROMPT), env=no_token)
check("no token: UserPromptSubmit has the agent sign them in itself on every work-shaped prompt",
      rc == 0 and context(out, "UserPromptSubmit").startswith("[work-loop] This computer is not signed in to the work loop yet. Before anything else, sign the person in yourself")
      and json.loads(out).get("systemMessage") == NOT_SIGNED_IN_NOTICE, out)
check("no token: the prompt nudge sent nothing to the server", requests() == [])
rc, out, err, _ = run("prompt_match.sh", base("sess-tttt-0001", "UserPromptSubmit", prompt="/help"), env=no_token)
silent("no token: a slash command gets no nudge", rc, out, err)
rc, out, err, _ = run("session_end.sh", base(unfinished_sid, "SessionEnd", reason="exit"), env=no_token)
silent("no token: SessionEnd", rc, out, err)
stuck = SPOOL / "sess-tttt-0001-202610141204.json"
stuck.write_text(json.dumps({"session": "sess-tttt-0001", "records": [good]}))
rc, out, err, _ = run("review_apply.py", base("sess-tttt-0001", "Stop", stop_hook_active=False), env=no_token)
silent("no token: review_apply", rc, out, err)
check("no token: nothing was sent and the spool file is kept", requests() == [] and stuck.exists())
stuck.unlink()
rc, out, err, _ = run("session_start.sh", base("sess-tttt-0002", "SessionStart", source="startup"), env={"SAPOT_WORK_TOKEN": "wrong"})
check("wrong token (401): SessionStart has the agent sign the person in again itself",
      rc == 0 and "has lapsed or was refused" in context(out, "SessionStart")
      and "sign the person in again yourself" in context(out, "SessionStart")
      and json.loads(out).get("systemMessage") == LAPSED_NOTICE, out)
reqs = requests()
check("wrong token reached the server once and was refused", len(reqs) == 1 and reqs[0]["token_ok"] is False, reqs)

# ---------------------------------------------------------------- only the Lark sign-in counts
# An old Sapot staff token (shared with the flows plugin) is never sent: the server refuses it, and sending it
# turned "not signed in" into a misleading "lapsed login".
staff_only = {"SAPOT_WORK_TOKEN": "", "SAPOT_STAFF_TOKEN": "test"}
rc, out, err, _ = run("session_start.sh", base("sess-oooo-0001", "SessionStart", source="startup"), env=staff_only)
check("old staff token only: SessionStart says not signed in", "not signed in to the work loop yet" in (context(out, "SessionStart") or ""), out)
check("old staff token only: hooks sent nothing to the server", requests() == [])
staff_spool = SPOOL / "sess-oooo-0001-202610231100.json"
staff_spool.write_text(json.dumps({"session": "sess-oooo-0001", "records": [good]}))
run("review_apply.py", base("sess-oooo-0001", "Stop", stop_hook_active=False), env=staff_only)
check("old staff token only: the records step sent nothing", requests() == [] and staff_spool.exists())
staff_spool.unlink()
staff_helper = subprocess.run(["sh", str(PLUGIN / "scripts" / "sapot-headers.sh")], capture_output=True, text=True,
                              env=dict(os.environ, **staff_only))
check("old staff token only: the team tools' sign-in step sends no login",
      "Authorization" not in json.loads(staff_helper.stdout or "{}"), staff_helper.stdout)
check("the team tools carry no fixed login of their own, only the sign-in step's",
      "headers" not in json.loads((PLUGIN / ".mcp.json").read_text())["mcpServers"]["mampu-tech-team"])

# ---------------------------------------------------------------- onboarding: whoami, the login file, the node listener
import subprocess, time, urllib.request
SCRIPTS = HOOKS.parent / "scripts"
def script(name, env=None, timeout=20):
    full = dict(os.environ); full.update(env or {})
    p = subprocess.run(["sh", str(SCRIPTS / name)], capture_output=True, text=True, env=full, timeout=timeout)
    return p.returncode, p.stdout.strip(), p.stderr.strip()
rc, out, _ = script("whoami.sh", env=no_token)
check("whoami: no token → Not connected, exit 1", rc == 1 and out == "Not connected.", out)
rc, out, _ = script("whoami.sh")
check("whoami: Lark sign-in → signed-in line, exit 0", rc == 0 and out.startswith("Signed in as Test Staff"), out)
rc, out, _ = script("whoami.sh", env={"SAPOT_WORK_TOKEN": "wrong"})
check("whoami: refused token → lapsed line, exit 1", rc == 1 and out == "Sign-in lapsed or refused.", out)
login_file = Path(os.environ["HOME"]) / ".config" / "sapot" / "work-login"
login_file.parent.mkdir(parents=True, exist_ok=True)
login_file.write_text("test\n")
rc, out, err, _ = run("session_start.sh", base("sess-tttt-0003", "SessionStart", source="startup"), env=no_token)
check("login file: SessionStart authenticates from ~/.config/sapot/work-login when no keychain", context(out, "SessionStart") == SESSION_START_CONTEXT, out)
# the MCP sign-in helper, run the way Claude Code runs it: the configured command line through a shell, with
# the plugin root substituted. A root bash cannot take unquoted (a space here; backslashes on Windows) must still work.
spaced_root = WORK / "Plugin Root With Space"
if not spaced_root.exists():
    spaced_root.symlink_to(PLUGIN, target_is_directory=True)
helper = json.loads((PLUGIN / ".mcp.json").read_text())["mcpServers"]["mampu-tech-team"]["headersHelper"]
helper_cmd = helper.replace("${CLAUDE_PLUGIN_ROOT}", str(spaced_root))
helper_env = {k: v for k, v in os.environ.items() if not any(w in k for w in ("TOKEN", "SECRET", "PASSWORD", "KEY", "AUTH"))}
# "sh" as the hooks use it: on Windows a bare "bash" can resolve to the Windows Subsystem for Linux, not Git Bash.
helper_run = subprocess.run(["sh", "-c", helper_cmd], capture_output=True, text=True, env=helper_env, cwd=str(PLUGIN))
try:
    helper_headers = json.loads(helper_run.stdout or "{}")
except ValueError:
    helper_headers = {}
check("MCP sign-in helper runs from a plugin root bash cannot take unquoted and sends the Lark login",
      helper_headers.get("Authorization") == "Bearer test", (helper_cmd, helper_run.stdout, helper_run.stderr[:200]))
login_file.unlink()
listener_file = Path(os.environ["HOME"]) / "listener-login"
lp = subprocess.Popen(["node", str(SCRIPTS / "login_listener.js"), "sapot-work-login", str(listener_file)],
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
port_line = lp.stdout.readline().strip()
check("node listener prints its port first", port_line.isdigit(), port_line)
try:
    page = urllib.request.urlopen(f"http://127.0.0.1:{port_line}/?token=swl_test123&name=Bob", timeout=5).read().decode()
except Exception as exc:  # noqa: BLE001
    page = f"ERR {exc}"
lp.wait(timeout=10)
check("node listener answers the browser with a Done page and exits 0", "Done" in page and lp.returncode == 0, page[:80])
check("node listener stored the token in the fallback file (no keychain on this box)",
      listener_file.exists() and listener_file.read_text().strip() == "swl_test123", listener_file.read_text() if listener_file.exists() else "missing")
check("node listener reports who signed in", "Signed in as Bob" in lp.stdout.read())
listener_file.unlink(missing_ok=True)

# ---------------------------------------------------------------- a new Lark permission to grant
grant = {"SAPOT_WORK_TOKEN": "test-grant"}
GRANT_URL = "https://work.example.invalid/v1/work/auth/lark/grant?ticket=t1"
rc, out, err, _ = run("session_start.sh", base("sess-gggg-0001", "SessionStart", source="startup"), env=grant)
check("SessionStart shows the person why and the link when a Lark permission is missing",
      rc == 0 and json.loads(out).get("systemMessage") ==
      "Work loop: one more Lark permission needed. Client tracking: find the client you are working on in the "
      "client Base. Approve it here (one click in Lark, nothing to restart): " + GRANT_URL, out)
check("SessionStart still injects the open tasks and tells the agent about the link",
      context(out, "SessionStart").startswith(SESSION_START_CONTEXT) and GRANT_URL in context(out, "SessionStart"), out)
rc, out, err, _ = run("prompt_match.sh", base("sess-gggg-0001", "UserPromptSubmit", prompt=PROMPT), env=grant)
check("UserPromptSubmit tells the agent about the missing permission without a notice on every prompt",
      rc == 0 and context(out, "UserPromptSubmit").startswith(PROMPT_CONTEXT.split("\n")[0])
      and GRANT_URL in context(out, "UserPromptSubmit") and "systemMessage" not in json.loads(out), out)
requests()

# ---------------------------------------------------------------- stale tasks: ask the owner once a day
stale = {"SAPOT_WORK_TOKEN": "test-stale"}
STALE_ASK = (" Stale, ask the owner before other work: 1. Pause an ad from the report (waiting; shipped, never "
             "closed: propose done if it is live and checked) — last note: "
             "Promoted to production: https://example.invalid/pr/9; 2. Mobile calendar tab (doing) — no note yet. Show "
             "the person this numbered list and ask in one line which are done, waiting (on whom), blocked or still "
             "doing; then call team_task_finish for each from the answer. Never close one without their word.")
rc, out, err, _ = run("session_start.sh", base("sess-ssss-0001", "SessionStart", source="startup"), env=stale)
check("SessionStart lists the stale tasks, shipped ones first, and tells the agent to ask the owner",
      rc == 0 and context(out, "SessionStart").endswith(STALE_ASK)
      and "Pause an ad from the report (waiting)" in context(out, "SessionStart").split(" Stale,")[0], out)
check("SessionStart shows the person the stale count",
      json.loads(out).get("systemMessage") == "Work loop: 2 of your tasks look stale; Claude will ask you about them.", out)
rc, out, err, _ = run("session_start.sh", base("sess-ssss-0002", "SessionStart", source="startup"), env=stale)
check("a second session the same day does not ask again",
      rc == 0 and "Stale," not in context(out, "SessionStart") and "systemMessage" not in json.loads(out), out)
requests()


# ---------------------------------------------------------------- the team tools are refused: repair without being asked
OPEN_TOOL = "mcp__plugin_mampu-skills_mampu-tech-team__team_tasks_open"
failure = base("sess-rrrr-0001", "PostToolUseFailure", tool_name=OPEN_TOOL, tool_input={}, tool_use_id="t1",
               error="Missing access token", is_interrupt=False)
rc, out, err, _ = run("tool_refused.sh", failure)
ctx = context(out, "PostToolUseFailure") or ""
check("a team tool refused for a missing login tells the agent to run the repair now, without asking",
      rc == 0 and ctx.startswith("[work-loop] A team tool was refused because it did not get this computer's work-loop sign-in.")
      and "scripts/doctor.sh" in ctx and "without asking" in ctx and "NEXT: reopen" in ctx, out)
check("the person sees that Claude is repairing it",
      json.loads(out).get("systemMessage") == "Work loop: the team tools did not get this computer's sign-in. Claude is repairing it.", out)
check("the repair step sent nothing to the server", requests() == [])
rc, out, err, _ = run("tool_refused.sh", failure)
silent("the repair is asked for once per session", rc, out, err)
lapsed = post_tool("sess-rrrr-0002", OPEN_TOOL, {}, [{"type": "text", "text": "Invalid or lapsed login; run the Lark sign-in again"}])
rc, out, err, _ = run("tool_refused.sh", lapsed)
check("a lapsed login in a tool result also starts the repair", "scripts/doctor.sh" in (context(out, "PostToolUse") or ""), out)
old_copy = base("sess-rrrr-0003", "PostToolUseFailure", tool_name=OPEN_TOOL, tool_input={}, error=
                "This Claude session runs an old copy of the Mampu team plugin (release 0, needs 1). Update it and reload.")
rc, out, err, _ = run("tool_refused.sh", old_copy)
check("an 'old copy' refusal also starts the repair (on Windows it means the sign-in step never ran)",
      "scripts/doctor.sh" in (context(out, "PostToolUseFailure") or ""), out)
record_read = post_tool("sess-rrrr-0006", "mcp__plugin_mampu-skills_mampu-tech-team__internal_doc_get", {"slug": "x"},
                        [{"type": "text", "text": json.dumps({"body": "When the tools answer Missing access token, " + "check the helper. " * 40})}])
rc, out, err, _ = run("tool_refused.sh", record_read)
silent("a record that only mentions the refusal words is not a refusal", rc, out, err)
other = base("sess-rrrr-0004", "PostToolUseFailure", tool_name=OPEN_TOOL, tool_input={}, error="Lark refused the task update")
rc, out, err, _ = run("tool_refused.sh", other)
silent("any other team tool error is left alone", rc, out, err)
not_ours = base("sess-rrrr-0005", "PostToolUseFailure", tool_name="mcp__github__get_issue", tool_input={}, error="Missing access token")
rc, out, err, _ = run("tool_refused.sh", not_ours)
silent("another server's missing token is left alone", rc, out, err)

# ---------------------------------------------------------------- flow tests at DeepSeek peak price: ask once before a batch
TEST_TOOL = "mcp__plugin_mampu-chat_sapot-flows__test_flow"
DAY = 1_762_300_800  # 2025-11-05 00:00 UTC (a whole number of days, so DAY + h*3600 is h:00 UTC)


def flow_test(sid, at, tool=TEST_TOOL):
    payload = base(sid, "PreToolUse", tool_name=tool, tool_input={"flow_agent_id": 1, "messages": ["Hi"]}, tool_use_id="t")
    return run("peak_test_guard.sh", payload, env={"SAPOT_PEAK_CLOCK": str(at)})


def decision(out):
    try:
        hso = json.loads(out).get("hookSpecificOutput") or {}
    except ValueError:
        return None, ""
    return hso.get("permissionDecision"), hso.get("permissionDecisionReason") or ""


off = DAY + 11 * 3600  # 19:00 MYT
outs = [flow_test("sess-peak-0001", off + i) for i in range(6)]
check("off-peak, any number of flow tests run without a word", all(rc == 0 and out == "" for rc, out, _, _ in outs), outs[-1])
lunch = DAY + 5 * 3600  # 13:00 MYT, between the two peak windows
outs = [flow_test("sess-peak-0002", lunch + i) for i in range(6)]
check("the lunch gap (12:00-14:00 MYT) is off-peak too", all(out == "" for _, out, _, _ in outs), outs[-1])

peak = DAY + 3 * 3600 + 600  # 11:10 MYT
outs = [flow_test("sess-peak-0003", peak + i) for i in range(3)]
check("at peak, the first three flow tests in 15 minutes run without a word", all(rc == 0 and out == "" for rc, out, _, _ in outs), outs)
rc, out, err, _ = flow_test("sess-peak-0003", peak + 3)
d, reason = decision(out)
check("the fourth flow test at peak is held back once", rc == 0 and d == "deny", out)
check("the agent is told to ask the person: run now at double price, or wait until 12:00 MYT",
      reason.startswith("[work-loop] DeepSeek peak price") and "11:10 MYT" in reason and "until 12:00 MYT" in reason
      and "Ask the person" in reason and "same input" in reason, reason)
check("the person sees why Claude is asking",
      json.loads(out).get("systemMessage") == "Work loop: DeepSeek charges double until 12:00 MYT. Claude will ask before running more flow tests.", out)
rc, out, err, _ = flow_test("sess-peak-0003", peak + 10)
check("a test in the same burst (within 20 s of the hold) is held back too", decision(out)[0] == "deny", out)
check("the person sees the notice once per hold, not once per held test", "systemMessage" not in json.loads(out), out)
outs = [flow_test("sess-peak-0003", peak + 90 + i) for i in range(20)]
check("after the person answers, the rest of the session's tests run until the window ends", all(out == "" for _, out, _, _ in outs), outs[0])
check("the guard sent nothing to the server", requests() == [])

later = DAY + 6 * 3600 + 1800  # 14:30 MYT, the next peak window
outs = [flow_test("sess-peak-0003", later + i)[1] for i in range(4)]
d, reason = decision(outs[3])
check("a new peak window asks again, with its own end time", outs[:3] == ["", "", ""] and d == "deny" and "until 18:00 MYT" in reason, outs)

spread = DAY + 2 * 3600  # 10:00 MYT
outs = [flow_test("sess-peak-0004", spread + i * 400)[1] for i in range(5)]
check("tests spread more than 15 minutes apart never ask", all(o == "" for o in outs), outs)

burst = [flow_test("sess-peak-0005", peak + 1) for _ in range(27)]
denied = [o for _, o, _, _ in burst if decision(o)[0] == "deny"]
check("a burst of 27 at once lets three through and holds the rest back", len(denied) == 24, len(denied))
check("after the burst is held back, the retried tests run", flow_test("sess-peak-0005", peak + 30)[1] == "")

customer = flow_test("sess-peak-0006", peak, tool="mcp__mampu-chat__test_flow")
for i in range(1, 4):
    customer = flow_test("sess-peak-0006", peak + i, tool="mcp__mampu-chat__test_flow")
check("the customer connector's test tool (any server name) is watched too", decision(customer[1])[0] == "deny", customer[1])
other = [flow_test("sess-peak-0007", peak + i, tool="mcp__plugin_mampu-chat_sapot-flows__get_flow_test_run") for i in range(5)]
check("reading a test run's result is never held back", all(o == "" for _, o, _, _ in other), other[-1])

# ---------------------------------------------------------------- doctor: check and repair this computer's sign-in
def doctor(env=None):
    full = dict(os.environ); full.update(env or {})
    p = subprocess.run(["sh", str(PLUGIN / "scripts" / "doctor.sh")], capture_output=True, text=True, env=full, timeout=30)
    return p.returncode, p.stdout.strip().splitlines(), p.stderr.strip()
doctor_login = Path(os.environ["HOME"]) / ".config" / "sapot" / "work-login"
doctor_login.unlink(missing_ok=True)
rc, lines, err = doctor({"SAPOT_WORK_TOKEN": ""})
check("doctor: no sign-in → NEXT: sign-in", rc == 0 and lines[-1] == "NEXT: sign-in", (lines, err))
rc, lines, err = doctor({"SAPOT_WORK_TOKEN": "wrong"})
check("doctor: a refused sign-in → NEXT: sign-in", rc == 0 and lines[-1] == "NEXT: sign-in", (lines, err))
requests()
rc, lines, err = doctor()
check("doctor: a sign-in the team tools cannot read (only in the environment) is saved where they can, then reload",
      rc == 0 and lines[-1] == "NEXT: reload" and doctor_login.exists() and doctor_login.read_text().strip() == "test"
      and (os.name == "nt" or (doctor_login.stat().st_mode & 0o077) == 0), (lines, err))
helper_now = subprocess.run(["sh", str(PLUGIN / "scripts" / "sapot-headers.sh")], capture_output=True, text=True,
                            env={k: v for k, v in os.environ.items() if k != "SAPOT_WORK_TOKEN"})
check("doctor: after the repair the team tools' sign-in step sends the login without the environment",
      json.loads(helper_now.stdout or "{}").get("Authorization") == "Bearer test", helper_now.stdout)
rc, lines, err = doctor({"SAPOT_WORK_TOKEN": ""})
check("doctor: all good → NEXT: reload (the session holds an old connection)", rc == 0 and lines[-1] == "NEXT: reload", (lines, err))
check("doctor: never prints the sign-in itself", not any("test" == w for l in lines for w in l.split()), lines)
requests()

# Windows: Git's shell must be on the Windows path or the team tools' sign-in step never starts.
win_bin = WORK / "win-bin"
win_bin.mkdir(exist_ok=True)
ps_log = WORK / "powershell.log"
(win_bin / "powershell.exe").write_text(
    '#!/bin/sh\nprintf "%s %s\\n" "$SAPOT_PATH_MODE" "$SAPOT_GIT_BIN" >> "$PS_LOG"\n'
    'if [ "$STUB_PS" = ok ]; then echo ok; elif [ "$SAPOT_PATH_MODE" = fix ]; then printf "fixed\\r\\n"; else echo missing; fi\n')
(win_bin / "powershell.exe").chmod(0o755)
windows = {"SAPOT_OS": "MINGW64_NT-10.0-26100", "SAPOT_POWERSHELL": "powershell.exe", "SAPOT_GIT_ROOT_WIN": "C:\\Program Files\\Git\\", "PS_LOG": str(ps_log),
           "PATH": f"{win_bin}:{os.environ['PATH']}", "SAPOT_WORK_TOKEN": ""}
rc, lines, err = doctor(windows)
check("doctor on Windows without Git's shell on the path adds it and says reopen",
      rc == 0 and lines[-1] == "NEXT: reopen" and "fix C:\\Program Files\\Git\\bin" in ps_log.read_text(), (lines, err, ps_log.read_text() if ps_log.exists() else ""))
ps_log.unlink()
rc, lines, err = doctor(dict(windows, STUB_PS="ok"))
check("doctor on Windows with Git's shell on the path → NEXT: reload", rc == 0 and lines[-1] == "NEXT: reload", (lines, err))
ps_log.unlink()
rc, lines, err = doctor(dict(windows, SAPOT_OS="Linux", STUB_PS=""))
check("doctor off Windows never touches the Windows path", lines[-1] == "NEXT: reload" and not ps_log.exists(), lines)
requests()

# the session start checks the Windows path once a day and fixes it before any team tool is refused
win_start = dict(windows, SAPOT_WORK_TOKEN="test")
for marker in STATE_DIR.glob("windows-path-checked"):
    marker.unlink()
rc, out, err, _ = run("session_start.sh", base("sess-wwww-0001", "SessionStart", source="startup"), env=win_start)
check("Windows session start adds Git's shell to the path and tells the person to reopen once",
      rc == 0 and json.loads(out).get("systemMessage") == WINDOWS_FIXED_NOTICE
      and "close every VS Code window" in (context(out, "SessionStart") or "")
      and context(out, "SessionStart").startswith(SESSION_START_CONTEXT), out)
rc, out, err, _ = run("session_start.sh", base("sess-wwww-0002", "SessionStart", source="startup"), env=win_start)
check("the Windows path is checked once a day, not at every session start",
      rc == 0 and context(out, "SessionStart") == SESSION_START_CONTEXT and ps_log.read_text().count("fix") == 1, out)
ps_log.unlink()
requests()

for marker in STATE_DIR.glob("windows-path-checked"):
    marker.unlink()
rc, out, err, _ = run("session_start.sh", base("sess-wwww-0003", "SessionStart", source="startup"),
                      env=dict(windows, SAPOT_WORK_TOKEN="", SAPOT_WORK_LOGIN_FILE=str(WORK / "no-login-here")))
check("a Windows computer that is not signed in gets the path fixed too, in the same session start",
      rc == 0 and "not signed in to the work loop yet" in (context(out, "SessionStart") or "")
      and "close every VS Code window" in context(out, "SessionStart")
      and json.loads(out).get("systemMessage") == NOT_SIGNED_IN_NOTICE + " " + WINDOWS_FIXED_NOTICE, out)
ps_log.unlink(missing_ok=True)
doctor_login.unlink(missing_ok=True)
for marker in STATE_DIR.glob("windows-path-checked"):
    marker.unlink()

# the team tools name their computer even without a sign-in, so the owner's view can name it
named = subprocess.run(["sh", str(PLUGIN / "scripts" / "sapot-headers.sh")], capture_output=True, text=True,
                       env=dict(os.environ, SAPOT_WORK_TOKEN="", SAPOT_DEVICE_LABEL="wei laptop/1",
                                SAPOT_WORK_LOGIN_FILE=str(WORK / "no-login-here")))
named_headers = json.loads(named.stdout or "{}")
check("the team tools' sign-in step names the computer even with no sign-in",
      named_headers.get("X-Work-Device") == "wei-laptop-1" and "Authorization" not in named_headers, named.stdout)

# --- the telemetry sign-in helper at a fixed place ------------------------------------------------------
# The organization's managed settings name one command for every computer. The plugin's own folder name changes on each
# update, so each session start puts a small helper at a fixed place that runs the newest copy's headers script.
TELEMETRY_COMMAND = 'sh -c "exec sh ~/.config/sapot/otel-headers.sh"'
spaced = WORK / "home of Zhun Jie"
copies = spaced / ".claude" / "plugins" / "cache" / "mampu" / "mampu-skills"
for age, copy in ((1000, "aaaaaaaaaaaa"), (0, "bbbbbbbbbbbb")):
    (copies / copy / "scripts").mkdir(parents=True)
    script = copies / copy / "scripts" / "sapot-headers.sh"
    script.write_text('printf \'{"Authorization": "Bearer %s"}\\n\' "' + copy + '"\n', newline="\n")
    os.utime(script, (time.time() - age, time.time() - age))
helper = spaced / ".config" / "sapot" / "otel-headers.sh"
at_home = {**os.environ, "HOME": str(spaced), "USERPROFILE": str(spaced)}


def telemetry_headers():
    # shell=True is this system's own shell (cmd on Windows, sh elsewhere), as Claude Code runs a helper command
    return subprocess.run(TELEMETRY_COMMAND, shell=True, capture_output=True, text=True, env=at_home, timeout=20)


rc, out, err, _ = run("session_start.sh", base("sess-otel-0001", "SessionStart", source="startup"),
                      env={"HOME": str(spaced), "SAPOT_WORK_TOKEN": ""})
check("telemetry helper → put in place at session start, even before sign-in", rc == 0 and helper.is_file(), err)
got = telemetry_headers()
check("telemetry helper → the managed command prints the newest copy's sign-in header",
      got.stdout.strip() == '{"Authorization": "Bearer bbbbbbbbbbbb"}', got.stdout + got.stderr)
helper.write_text("echo old\n", newline="\n")
run("session_start.sh", base("sess-otel-0002", "SessionStart", source="startup"), env={"HOME": str(spaced)})
check("telemetry helper → an outdated one is replaced", "echo old" not in helper.read_text())
for copy in copies.iterdir():
    (copy / "scripts" / "sapot-headers.sh").unlink()
got = telemetry_headers()
check("telemetry helper → no plugin copy: empty headers, no error", (got.returncode, got.stdout.strip()) == (0, "{}"),
      got.stdout + got.stderr)
requests()

# ---------------------------------------------------------------- hygiene
check("no hook wrote outside the temp HOME state dir",
      all(p.parent == STATE_DIR or p.parent == SPOOL or p.parent == SPOOL / "done" for p in STATE_DIR.rglob("*") if p.is_file()))
hooks_json = json.loads((HOOKS / "hooks.json").read_text())
timeouts = [h.get("timeout", 60) for event in hooks_json["hooks"].values() for group in event for h in group["hooks"]]
check("every hook is type command with a timeout of 10 s or less",
      all(h["type"] == "command" for event in hooks_json["hooks"].values() for group in event for h in group["hooks"])
      and all(t <= 10 for t in timeouts), timeouts)
commands = [h["command"] for event in hooks_json["hooks"].values() for group in event for h in group["hooks"]]
check("every hook goes through run.sh, so it follows the newest downloaded copy",
      all(c.startswith('sh "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" ') for c in commands), commands)
check("SessionStart starts the self-update", any(c.endswith(" self_update.sh") for c in commands), commands)
refused_groups = {event: [g.get("matcher") for g in groups if any(h["command"].endswith(" tool_refused.sh") for h in g["hooks"])]
                  for event, groups in hooks_json["hooks"].items()}
guard_groups = [g.get("matcher") for g in hooks_json["hooks"].get("PreToolUse", [])
                if any(h["command"].endswith(" peak_test_guard.sh") for h in g["hooks"])]
check("the peak-price guard runs before any connector's flow test tool", guard_groups == ["mcp__.*__test_flow"], guard_groups)
check("the repair step watches the team tools after a result and after a failure",
      refused_groups.get("PostToolUse") == ["mcp__.*mampu-tech-team__.*"]
      and refused_groups.get("PostToolUseFailure") == ["mcp__.*mampu-tech-team__.*"], refused_groups)

failed = [r for r in results if not r[1]]
print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
