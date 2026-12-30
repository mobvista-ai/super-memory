"""Run one round of harness-driven distillation."""

import argparse
import json
import math
import os
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from .harnesses import WORKERS, find_binary, harness_home, worker_command
from .locks import file_lock
from .state import State

TITLE = "super-memory digest"


def shell_command(args: list[str], windows: bool) -> str:
    if windows:
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
    return shlex.join(args)


def memory_command() -> list[str]:
    name = "supermemory.exe" if os.name == "nt" else "supermemory"
    entry = Path(sys.executable).with_name(name)
    if entry.is_file():
        return [str(entry)]
    return [sys.executable, "-X", "utf8", "-m", "super_memory.cli"]


def ready(cli: list[str], idle: int) -> bool:
    result = subprocess.run(
        [*cli, "pending", "--json", "--idle-seconds", str(idle), "--limit", "1"],
        stdout=subprocess.PIPE, encoding="utf-8", check=True,
        env=dict(os.environ, PYTHONIOENCODING="utf-8"),
    )
    queue = json.loads(result.stdout)
    if not isinstance(queue, dict) or not isinstance(queue.get("sessions"), list):
        raise ValueError("expected a sessions list from pending")
    if queue["sessions"]:
        return True
    deferred = queue.get("deferred_sessions")
    detail = f", {deferred} active session(s) deferred" if deferred else ""
    log(f"no ready pending sessions{detail}, skip")
    return False


def log(message: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}", flush=True)


def claude_event(event: dict) -> bool:
    kind = event.get("type")
    if kind == "system" and event.get("subtype") == "init":
        print(f"worker started (model: {event.get('model', 'unknown')})", flush=True)
    elif kind == "system" and event.get("subtype") == "status":
        print(f"worker status: {event.get('status', 'unknown')}", flush=True)
    elif kind == "stream_event":
        inner = event.get("event", {})
        if inner.get("type") == "content_block_start" and inner.get("content_block", {}).get("type") == "thinking":
            print("worker thinking...", flush=True)
        delta = inner.get("delta", {})
        if inner.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
            print(delta.get("text", ""), end="", flush=True)
    elif kind == "assistant":
        for block in event.get("message", {}).get("content", []):
            if block.get("type") == "tool_use":
                inputs = block.get("input", {})
                detail = inputs.get("command") or inputs.get("file_path") or ""
                suffix = f": {detail.splitlines()[0][:160]}" if detail else ""
                print(f"\n[tool] {block.get('name', 'unknown')}{suffix}", flush=True)
    elif kind == "result":
        print(flush=True)
        if event.get("is_error"):
            error = event.get("error") or event.get("result", "Claude Code digest failed")
            print(json.dumps({"type": "error", "error": error}, ensure_ascii=False), file=sys.stderr, flush=True)
            return True
    return False


def run_stream(worker: str, command: list[str], cwd: Path, env: dict[str, str]) -> int:
    failed = False
    with subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, encoding="utf-8", errors="replace") as child:
        for line in child.stdout:
            if worker == "opencode":
                print(line, end="", flush=True)
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if worker == "claude":
                failed = claude_event(event) or failed
            elif event.get("type") == "error":
                print(line, end="", file=sys.stderr, flush=True)
                failed = True
        return child.wait() or int(failed)


def run_worker(worker: str, workdir: Path, cli: list[str], state_dir: Path, idle: int, limit: int) -> int:
    binary = find_binary(worker)
    if binary is None:
        key = f"{worker.upper()}_BIN"
        detail = f"{key}={os.environ[key]} is unavailable" if os.environ.get(key) else f"set {key}"
        print(f"{worker} CLI not found; {detail}", file=sys.stderr)
        return 1

    skill = harness_home(worker) / "skills" / "super-memory" / "SKILL.md"
    env = dict(os.environ, PYTHONIOENCODING="utf-8",
               SM_DIGEST_IDLE_SECONDS=str(idle), SM_DIGEST_MAX_SESSIONS=str(limit))
    cwd = workdir
    if worker == "codex":
        cwd = Path(os.environ.get("CODEX_CWD") or workdir).expanduser().resolve()
        sandbox = os.environ.get("CODEX_SANDBOX") or "danger-full-access"
        options = ["exec", "--ephemeral", "--skip-git-repo-check", "-s", sandbox,
                   "-c", 'approval_policy="never"', "-C", str(cwd)]
        if sandbox == "workspace-write":
            options += ["--add-dir", str(state_dir)]
    elif worker == "opencode":
        options = ["run"]
        if env.get("OPENCODE_MODEL"):
            options += ["--model", env["OPENCODE_MODEL"]]
        options += ["--title", TITLE, "--dangerously-skip-permissions", "--dir", str(cwd), "--format", "json"]
    elif worker == "claude":
        options = ["-p", "--no-session-persistence", "--permission-mode", "bypassPermissions",
                   "--verbose", "--output-format", "stream-json", "--include-partial-messages"]
    else:
        options = ["-p"]

    state_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="digest-", dir=state_dir) as scratch:
        checkpoint = str(Path(scratch) / "pending.json")
        ops = str(Path(scratch) / "ops.json")
        windows = os.name == "nt"
        pending = shell_command([*cli, "pending", "--json", "--idle-seconds", str(idle),
                                 "--limit", "N", "--output", checkpoint], windows)
        apply = shell_command([*cli, "apply", "--ops", ops, "--checkpoint", checkpoint], windows)
        prompt = (
            f'{TITLE} 你是无人值守的记忆蒸馏 worker。按 "{skill}" 的协议二和 Wiki 原则处理会话。'
            f"运行 {pending}，N 替换为 5 与本轮剩余配额的较小者。"
            f'把 ops JSON 写入 "{ops}"（UTF-8），然后执行 {apply}。'
            f"这些临时文件路径用于本轮。重复直至本轮处理 {limit} 个会话或没有积压。"
            "无可记内容的会话也用 ops: [] 确认。不要询问用户，不要做与记忆消化无关的事。"
            "完成后用一行总结处理了几条会话、创建或更新了哪些页面。"
        )
        log(f"pending backlog found, starting {worker} digest ({limit} sessions max)")
        try:
            command = [*worker_command(worker, binary), *options, prompt]
            if worker in ("opencode", "claude"):
                status = run_stream(worker, command, cwd, env)
            else:
                status = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL).returncode
        except (OSError, ValueError) as error:
            print(f"{worker} could not start: {error}", file=sys.stderr)
            return 1
    if status == 0:
        log("digest finished")
    return status


def retry_delays() -> tuple[float, float]:
    value = os.environ.get("SM_DIGEST_RETRY_BACKOFF_SECONDS", "300,900")
    try:
        delays = tuple(float(item) for item in value.split(","))
    except ValueError:
        delays = ()
    if len(delays) != 2 or any(not math.isfinite(delay) or delay < 0 for delay in delays):
        raise ValueError("SM_DIGEST_RETRY_BACKOFF_SECONDS must contain two non-negative numbers")
    return delays


def retry_workers(preferred: str, workdir: Path, cli: list[str], state_dir: Path, idle: int, limit: int) -> int:
    delays = retry_delays()
    candidates = ([preferred] if preferred != "auto" else []) + [
        name for name in WORKERS if name != preferred and find_binary(name)
    ]
    if not candidates:
        print("no codex, opencode, kimi, or claude CLI found; set CODEX_BIN, OPENCODE_BIN, KIMI_BIN, or CLAUDE_BIN",
              file=sys.stderr)
        return 1
    remaining = limit
    state_path = state_dir / "state.json"
    status = 0
    for index, name in enumerate(candidates):
        for attempt in range(3):
            if (index or attempt) and not ready(cli, idle):
                return 0
            before = State(state_path).files
            status = run_worker(name, workdir, cli, state_dir, idle, remaining)
            if status == 0:
                return 0
            after = State(state_path).files
            remaining -= sum(value != before.get(key) for key, value in after.items())
            if remaining <= 0:
                return 0
            if attempt < 2:
                delay = delays[attempt]
                print(f"{name} attempt {attempt + 1} failed; retrying in {delay:g} seconds", flush=True)
                time.sleep(delay)
        if index + 1 < len(candidates):
            print(f"{name} failed 3 times; switching to {candidates[index + 1]}", flush=True)
    print("no eligible digest worker remains after three attempts each", flush=True)
    return status


def digest(args: argparse.Namespace) -> int:
    try:
        idle = args.idle_seconds
        if idle is None:
            idle = int(os.environ.get("SM_DIGEST_IDLE_SECONDS") or "0")
        if idle < 0:
            raise ValueError("--idle-seconds/SM_DIGEST_IDLE_SECONDS must be non-negative")
        limit = args.max_sessions
        if limit is None:
            maximum = os.environ.get("SM_DIGEST_MAX_SESSIONS")
            limit = int(maximum) if maximum else int(os.environ.get("SM_DIGEST_BATCHES") or "10") * 5
        if limit <= 0:
            raise ValueError("--max-sessions/SM_DIGEST_MAX_SESSIONS must be positive")
        worker = args.only or os.environ.get("SM_DIGEST_WORKER") or "auto"
        if worker not in ("auto", *WORKERS):
            raise ValueError("SM_DIGEST_WORKER must be auto, codex, opencode, kimi, or claude")

        state_dir = Path(args.state_dir).expanduser().resolve()
        lock = Path(os.environ.get("SM_DIGEST_LOCK_FILE") or state_dir / "digest.lock")
        cli = memory_command()
        cli += ["--state-dir", str(state_dir), "--wiki-dir", str(Path(args.wiki_dir).expanduser().resolve())]
        workdir = Path(args.workdir).expanduser().resolve()
        with file_lock(lock, blocking=False) as acquired:
            if not acquired:
                log("another digest is running, skip")
                return 0
            if not ready(cli, idle):
                return 0
            if args.only:
                return run_worker(worker, workdir, cli, state_dir, idle, limit)
            return retry_workers(worker, workdir, cli, state_dir, idle, limit)
    except subprocess.CalledProcessError as error:
        print(f"pending failed with exit code {error.returncode}", file=sys.stderr)
        return error.returncode
    except (OSError, ValueError) as error:
        print(f"digest: {error}", file=sys.stderr)
        return 2
