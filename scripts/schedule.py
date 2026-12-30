"""Register the same digest command with the host scheduler."""

import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

from super_memory.harnesses import HOME_VARIABLES, WORKERS, find_binary
from super_memory.locks import file_lock

LABEL = "com.supermemory.digest"
UNIT = "supermemory-digest"
CRON_START = "# super-memory digest:start"
CRON_END = "# super-memory digest:end"
INTERVAL = 300


def memory_dir() -> Path:
    return Path.home() / ".super-memory"


def settings_path() -> Path:
    return memory_dir() / "schedule.json"


def settings() -> dict:
    try:
        return json.loads(settings_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def launch_agent() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def unit_dir(config_home: str | None = None) -> Path:
    return Path(config_home or Path.home() / ".config") / "systemd" / "user"


def cron_active() -> bool:
    for path in Path("/proc").glob("[0-9]*/comm"):
        try:
            if path.read_text(encoding="ascii", errors="ignore").strip() in ("cron", "crond"):
                return True
        except OSError:
            continue
    return False


def backend() -> str:
    if sys.platform == "darwin":
        return "launchd"
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "linux":
        if os.environ.get("KUBERNETES_SERVICE_HOST"):
            return "runtime"
        if shutil.which("systemctl") and subprocess.run(
            ["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode == 0:
            return "systemd"
        if shutil.which("crontab") and cron_active():
            return "cron"
        raise ValueError("Linux requires an active user systemd manager or a running cron service")
    raise ValueError(f"no digest scheduler for {sys.platform}")


def capture_environment(homes: dict[str, Path], previous: dict, kind: str) -> dict[str, str]:
    keys = (
        "PATH", "CODEX_CWD", "CODEX_SANDBOX", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
        "OPENCODE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH",
        "SM_DIGEST_IDLE_SECONDS", "SM_DIGEST_MAX_SESSIONS", "SM_DIGEST_RETRY_BACKOFF_SECONDS",
    )
    saved = previous.get("env", {})
    if kind == "launchd" and launch_agent().is_file():
        saved = saved | plistlib.loads(launch_agent().read_bytes()).get("EnvironmentVariables", {})
    persistent = ("SM_DIGEST_WORKER", "OPENCODE_MODEL", *(f"{name.upper()}_BIN" for name in WORKERS))
    env = {name: os.environ.get(name) or saved[name] for name in persistent
           if os.environ.get(name) or saved.get(name)}
    env.update({name: os.environ[name] for name in keys if os.environ.get(name)})
    env.update({HOME_VARIABLES[name]: str(path) for name, path in homes.items()})
    for name in WORKERS:
        key = f"{name.upper()}_BIN"
        if key in env and not os.environ.get(key) and not Path(env[key]).is_file():
            del env[key]
        if key not in env:
            binary = find_binary(name)
            if binary:
                env[key] = str(binary)
    # Runtime jobs inherit fresh provider credentials from their container.
    return env


def command(python: Path, repo: Path, mode: str) -> list[str]:
    return [str(python), "-X", "utf8", str(repo / "install.py"), mode]


def detach(args: list[str], repo: Path) -> None:
    with (memory_dir() / "digest.log").open("ab") as log:
        subprocess.Popen(args, cwd=repo, stdin=subprocess.DEVNULL, stdout=log,
                         stderr=subprocess.STDOUT, start_new_session=True)


def launchd_register(args: list[str], env: dict) -> None:
    path = launch_agent()
    path.parent.mkdir(parents=True, exist_ok=True)
    log = str(memory_dir() / "digest.log")
    data = {
        "Label": LABEL,
        "ProgramArguments": args,
        "StartCalendarInterval": [{"Minute": minute} for minute in range(0, 60, 5)],
        "RunAtLoad": True,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": env,
    }
    path.write_bytes(plistlib.dumps(data))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], stderr=subprocess.DEVNULL)
    subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)


def systemd_register(args: list[str], config_home: str | None = None) -> None:
    directory = unit_dir(config_home)
    directory.mkdir(parents=True, exist_ok=True)
    # systemd expands environment variables and specifiers in ExecStart.
    line = " ".join(json.dumps(arg, ensure_ascii=False).replace("$", "$$").replace("%", "%%") for arg in args)
    (directory / f"{UNIT}.service").write_text(
        "[Unit]\nDescription=Super Memory digest\n\n[Service]\n"
        f"Type=oneshot\nExecStart={line}\n", encoding="utf-8",
    )
    (directory / f"{UNIT}.timer").write_text(
        "[Unit]\nDescription=Run Super Memory digest every five minutes\n\n"
        "[Timer]\nOnCalendar=*:0/5\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n",
        encoding="utf-8",
    )
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"], check=True)
    subprocess.run(["systemctl", "--user", "start", "--no-block", f"{UNIT}.service"], check=True)


def cron_update(args: list[str] | None = None) -> None:
    result = subprocess.run(["crontab", "-l"], capture_output=True, text=True, encoding="utf-8",
                            env=dict(os.environ, LC_ALL="C"))
    if result.returncode and not any(msg in result.stderr for msg in ("no crontab", "No such file")):
        raise ValueError(result.stderr.strip() or "could not read the existing crontab")
    lines = result.stdout.splitlines()
    if CRON_START in lines:
        start = lines.index(CRON_START)
        try:
            end = lines.index(CRON_END, start)
        except ValueError as error:
            raise ValueError("incomplete super-memory block in crontab") from error
        del lines[start:end + 1]
    elif args is None:
        return
    if args:
        line = shlex.join(args).replace("%", r"\%")
        lines.extend([CRON_START, f"*/5 * * * * {line}", f"@reboot {line}", CRON_END])
    subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n", encoding="utf-8", check=True)


def windows_task_name() -> str:
    output = subprocess.check_output(["whoami.exe", "/user", "/fo", "csv", "/nh"])
    match = re.search(rb"S-1-\d+(?:-\d+)+", output)
    if not match:
        raise ValueError("could not determine the Windows user's SID")
    return "SuperMemoryDigest-" + match[0].decode("ascii")


def windows_register(args: list[str], repo: Path, name: str) -> None:
    sid = name.removeprefix("SuperMemoryDigest-")
    executable = Path(args[0])
    pythonw = executable.with_name("pythonw.exe")
    program = pythonw if pythonw.is_file() else executable
    arguments = subprocess.list2cmdline(args[1:])
    first_check = (datetime.now().astimezone() + timedelta(minutes=5)).isoformat(timespec="seconds")
    xml = f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <TimeTrigger><Repetition><Interval>PT5M</Interval></Repetition>
      <StartBoundary>{first_check}</StartBoundary>
    </TimeTrigger>
    <LogonTrigger><UserId>{sid}</UserId></LogonTrigger>
  </Triggers>
  <Principals><Principal id="User">
    <UserId>{sid}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
  </Settings>
  <Actions Context="User"><Exec>
    <Command>{escape(str(program))}</Command>
    <Arguments>{escape(arguments)}</Arguments>
    <WorkingDirectory>{escape(str(repo))}</WorkingDirectory>
  </Exec></Actions>
</Task>
'''
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "task.xml"
        path.write_text(xml, encoding="utf-16")
        subprocess.run(["schtasks.exe", "/Create", "/TN", name, "/XML", str(path), "/F"], check=True)
    subprocess.run(["schtasks.exe", "/Run", "/TN", name], check=True)


def register(repo: Path, python: Path, homes: dict[str, Path], kind: str) -> None:
    previous = settings()
    env = capture_environment(homes, previous, kind)
    if previous.get("kind") not in (None, kind):
        unregister()
    name = windows_task_name() if kind == "windows" else ""
    data = {"kind": kind, "repo": str(repo), "env": env, "task": name}
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    args = command(python, repo, "--run-scheduled")
    if kind == "launchd":
        launchd_register(args, env)
    elif kind == "systemd":
        systemd_register(args, env.get("XDG_CONFIG_HOME"))
    elif kind == "cron":
        cron_update(args)
        detach(args, repo)
    elif kind == "windows":
        windows_register(args, repo, name)
    else:
        resume(repo, python)
    print(f"Scheduled digest: {name or kind}")


def unregister() -> None:
    data = settings()
    kind = data.get("kind")
    if kind == "launchd" or (sys.platform == "darwin" and launch_agent().is_file()):
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], stderr=subprocess.DEVNULL)
        launch_agent().unlink(missing_ok=True)
    elif kind == "systemd":
        directory = unit_dir(data["env"].get("XDG_CONFIG_HOME"))
        timer = directory / f"{UNIT}.timer"
        if timer.is_file():
            subprocess.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], check=True)
            timer.unlink()
        (directory / f"{UNIT}.service").unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    elif kind == "cron":
        cron_update()
    elif kind == "windows":
        query = subprocess.run(["schtasks.exe", "/Query", "/TN", data["task"]],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if query.returncode == 0:
            subprocess.run(["schtasks.exe", "/Delete", "/TN", data["task"], "/F"], check=True)
    settings_path().unlink(missing_ok=True)


def run_scheduled(repo: Path, python: Path) -> int:
    data = settings()
    if data.get("repo") != str(repo):
        return 0
    env = data["env"] | os.environ if data["kind"] == "launchd" else os.environ | data["env"]
    env.setdefault("SM_DIGEST_IDLE_SECONDS", "600")
    env.setdefault("SM_DIGEST_MAX_SESSIONS", "5")
    args = [str(python), "-X", "utf8", "-m", "super_memory.cli", "digest", "--workdir", str(repo)]
    with (memory_dir() / "digest.log").open("a", encoding="utf-8") as log:
        try:
            status = subprocess.run(args, cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT,
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0).returncode
        except OSError as error:
            log.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} could not start scheduled digest: {error}\n")
            return 1
        if status:
            log.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} scheduled digest exited with status {status}\n")
    return status


def resume(repo: Path, python: Path) -> None:
    data = settings()
    if data.get("kind") == "runtime" and data.get("repo") == str(repo):
        with file_lock(memory_dir() / "runtime.lock", blocking=False) as idle:
            if not idle:
                return
        detach(command(python, repo, "--runtime-loop"), repo)


def runtime_loop(repo: Path, python: Path) -> None:
    with file_lock(memory_dir() / "runtime.lock", blocking=False) as acquired:
        if not acquired:
            return
        data = settings()
        while data.get("kind") == "runtime" and data.get("repo") == str(repo):
            start = time.monotonic()
            run_scheduled(repo, python)
            time.sleep(INTERVAL - (time.monotonic() - start) % INTERVAL)
            data = settings()
