#!/usr/bin/env python3
"""Install Super Memory and register its digest task for the current user."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

if sys.version_info < (3, 11):
    sys.exit("Super Memory requires Python 3.11 or newer.")

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO / "src"))

from scripts import codex_config, schedule
from super_memory.digest import shell_command
from super_memory.harnesses import WORKERS, find_binary, harness_home
from super_memory.locks import file_lock

WINDOWS = sys.platform == "win32"
BIN = REPO / ".venv" / ("Scripts" if WINDOWS else "bin")
PYTHON = BIN / ("python.exe" if WINDOWS else "python")
CLI = BIN / ("supermemory.exe" if WINDOWS else "supermemory")
BLOCK_START = "<!-- super-memory:start -->"
BLOCK_END = "<!-- super-memory:end -->"
BLOCK = re.compile(rf"(?ms)^{re.escape(BLOCK_START)}[ \t]*\n.*?^{re.escape(BLOCK_END)}[ \t]*\n?")


def write_text(path: Path, content: str) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(content)
        except OSError:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        if path.exists():
            shutil.copymode(path, temp)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def update_instructions(path: Path, block: str | None) -> None:
    original = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
    existing = BLOCK.sub("", original)
    if BLOCK_START in existing or BLOCK_END in existing:
        raise ValueError(f"incomplete Super Memory protocol block in {path}")
    content = existing
    if block:
        if not existing or existing.endswith("\n\n"):
            separator = ""
        else:
            separator = "\n" if existing.endswith("\n") else "\n\n"
        content += separator + block.rstrip("\n") + "\n"
    if content != original:
        write_text(path, content)


def skill_text(worker: str) -> str:
    text = (REPO / worker / "SKILL.md").read_text(encoding="utf-8")
    if WINDOWS:
        text = text.replace(" > /tmp/sm-pending.json", " --output $pending")
        text = text.replace("/tmp/sm-pending.json", "$pending").replace("/tmp/sm-ops.json", "$ops")
        text = text.replace("$SM ", "& $SM ").replace("```bash", "```powershell")
        assignment = shell_command([str(CLI)], True).removeprefix("& ")
        return text.replace(
            "SM=@SUPERMEMORY_CLI@",
            f"$SM = {assignment}\n"
            "$pending = Join-Path ([IO.Path]::GetTempPath()) 'sm-pending.json'\n"
            "$ops = Join-Path ([IO.Path]::GetTempPath()) 'sm-ops.json'",
        )
    return text.replace("@SUPERMEMORY_CLI@", shell_command([str(CLI)], False)).replace("$SM ", '"$SM" ')


def snippet(worker: str, skill: Path, filename: str) -> str:
    text = (REPO / worker / f"{Path(filename).stem}.snippet.md").read_text(encoding="utf-8")
    text = re.sub(r"`[^`\n]+/skills/super-memory/SKILL\.md`", lambda _: f"`{skill}`", text)
    return text.replace("@SUPERMEMORY_CLI@", shell_command([str(CLI)], WINDOWS))


def install_harness(worker: str, home: Path, runtime: bool) -> None:
    filename = "CLAUDE.md" if worker == "claude" else "AGENTS.md"
    skill = home / "skills" / "super-memory" / "SKILL.md"
    write_text(skill, skill_text(worker))
    block = snippet(worker, skill, filename)
    managed = False
    try:
        update_instructions(home / filename, block)
    except OSError:
        if worker != "codex" or not runtime or not os.environ.get("CODEX_CWD"):
            raise
        workspace = Path(os.environ["CODEX_CWD"]).expanduser() / filename
        if workspace.resolve() == (home / filename).resolve():
            raise
        update_instructions(workspace, block)
        print(f"Codex recall instructions installed in {workspace}")
        managed = True
    if worker == "codex":
        config = home / "config.toml"
        if runtime and config.is_file() and (managed or not os.access(config, os.W_OK)):
            print(f"Using the runtime-managed Codex configuration at {config}")
        else:
            try:
                if codex_config.cmd_install(config, str(schedule.memory_dir())):
                    print(f"Check the Codex writable roots in {config}", file=sys.stderr)
            except OSError as error:
                print(f"Could not update {config}: {error}", file=sys.stderr)
    print(f"Installed {worker} Skill at {skill}")


def uninstall(workers: list[str], homes: dict[str, Path], purge: bool) -> None:
    if len(workers) == len(WORKERS):
        schedule.unregister()

    def remove_harnesses() -> None:
        for worker in workers:
            home = homes[worker]
            filename = "CLAUDE.md" if worker == "claude" else "AGENTS.md"
            agents = [home / filename]
            if worker == "codex" and os.environ.get("CODEX_CWD"):
                agents.append(Path(os.environ["CODEX_CWD"]).expanduser() / filename)
            for path in dict.fromkeys(agents):
                update_instructions(path, None)
            skill = home / "skills" / "super-memory"
            if skill.is_dir():
                shutil.rmtree(skill)
            if worker == "codex":
                config = home / "config.toml"
                if config.is_file() and os.access(config, os.W_OK):
                    codex_config.cmd_remove(config, str(schedule.memory_dir()))
            print(f"Removed {worker} integration")

    if not purge:
        remove_harnesses()
        print(f"Memory data kept at {schedule.memory_dir()}")
        return
    lock = Path(os.environ.get("SM_DIGEST_LOCK_FILE") or schedule.memory_dir() / "digest.lock")
    with file_lock(lock, blocking=False) as acquired:
        if not acquired:
            raise ValueError("A digest is running. Retry --purge after the current run finishes.")
        remove_harnesses()
    shutil.rmtree(schedule.memory_dir())
    if BIN.parent.is_dir():
        shutil.rmtree(BIN.parent)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--uninstall", action="store_true", help="remove the installed integration and task")
    action.add_argument("--resume", action="store_true", help="resume an enabled scheduler at container startup")
    action.add_argument("--runtime-loop", action="store_true", help=argparse.SUPPRESS)
    action.add_argument("--run-scheduled", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-scheduler", "--no-launchd", action="store_true",
                        help="install the CLI and Skills without changing scheduled tasks")
    parser.add_argument("--harness", choices=(*WORKERS, "all"), action="append",
                        help="limit the installation or removal to this harness (repeatable)")
    parser.add_argument("--purge", action="store_true", help="also delete memory data and .venv on full uninstall")
    args = parser.parse_args()
    if args.purge and (not args.uninstall or args.harness
                       and "all" not in args.harness and set(args.harness) != set(WORKERS)):
        parser.error("--purge requires a full uninstall")

    try:
        if args.resume:
            schedule.resume(REPO, PYTHON)
            return 0
        if args.run_scheduled:
            return schedule.run_scheduled(REPO, PYTHON)
        if args.runtime_loop:
            schedule.runtime_loop(REPO, PYTHON)
            return 0

        homes = {name: harness_home(name).absolute() for name in WORKERS}
        selected = set(args.harness or ["all"])
        if "all" in selected:
            selected = {name for name, home in homes.items()
                        if args.uninstall or home.is_dir() or find_binary(name)}
        if not selected:
            raise ValueError("No supported harness detected. Use --harness to select one explicitly.")
        workers = [name for name in WORKERS if name in selected]
        if args.uninstall:
            uninstall(workers, homes, args.purge)
            return 0

        kind = None if args.no_scheduler else schedule.backend()
        if not PYTHON.is_file():
            subprocess.run([sys.executable, "-m", "venv", str(BIN.parent)], check=True)
        pip = BIN / ("pip.exe" if WINDOWS else "pip")
        subprocess.run([str(pip), "install", "-q", "-e", str(REPO)], check=True)
        subprocess.run([str(CLI), "--help"], check=True, stdout=subprocess.DEVNULL)
        runtime = sys.platform == "linux" and bool(os.environ.get("KUBERNETES_SERVICE_HOST"))
        for worker in workers:
            install_harness(worker, homes[worker], runtime)
        if kind:
            schedule.register(REPO, PYTHON, homes, kind)
        print(f"CLI: {CLI}")
        if kind == "runtime":
            print(f"Run at container startup to resume scheduling: {shell_command(schedule.command(PYTHON, REPO, '--resume'), False)}")
        subprocess.run([str(CLI), "status"])
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Super Memory: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
