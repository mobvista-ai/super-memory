"""Find harness configuration and CLI entry points for both installation and digestion."""

import os
import shutil
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

WORKERS = ("codex", "opencode", "kimi", "claude")
HOME_VARIABLES = {
    "codex": "CODEX_HOME",
    "opencode": "OPENCODE_CONFIG_HOME",
    "kimi": "KIMI_CODE_HOME",
    "claude": "CLAUDE_CONFIG_DIR",
}


def harness_home(worker: str) -> Path:
    configured = os.environ.get(HOME_VARIABLES[worker])
    if worker == "opencode":
        configured = configured or os.environ.get("OPENCODE_CONFIG_DIR")
        default = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode"
    else:
        default = Path.home() / (".kimi-code" if worker == "kimi" else f".{worker}")
    return Path(configured).expanduser() if configured else default


def find_binary(worker: str) -> Path | None:
    explicit = os.environ.get(f"{worker.upper()}_BIN")
    if explicit:
        path = Path(explicit).expanduser()
        return path.absolute() if path.is_file() and os.access(path, os.X_OK) else None
    on_path = shutil.which(worker)
    if on_path:
        return Path(on_path).absolute()

    suffix = ".exe" if os.name == "nt" else ""
    name = worker + suffix
    candidates = [Path.home() / ".local" / "bin" / name]
    if worker == "codex":
        candidates.insert(0, Path("/Applications/ChatGPT.app/Contents/Resources/codex"))
        try:
            package = distribution("openai-codex-cli-bin")
        except PackageNotFoundError:
            pass
        else:
            candidates.extend(Path(package.locate_file(p)) for p in package.files or ()
                              if p.name == name and p.parent.name == "bin")
    elif worker == "opencode":
        candidates.insert(0, Path.home() / ".opencode" / "bin" / name)
    elif worker == "kimi":
        candidates.insert(0, harness_home(worker) / "bin" / name)
    return next((p for p in candidates if p.is_file() and os.access(p, os.X_OK)), None)


def worker_command(worker: str, binary: Path) -> list[str]:
    if os.name != "nt" or binary.suffix.lower() not in (".cmd", ".bat"):
        return [str(binary)]

    # Resolve npm's Windows shims without passing prompt arguments through cmd.
    packages = {
        "codex": ("@openai/codex/bin/codex.js",),
        "opencode": ("opencode-ai/bin/opencode.exe", "opencode-ai/bin/opencode"),
        "claude": ("@anthropic-ai/claude-code/bin/claude.exe", "@anthropic-ai/claude-code/cli.js"),
    }
    for target in packages.get(worker, ()):
        entry = binary.parent / "node_modules" / target
        if entry.is_file():
            if entry.suffix == ".exe":
                return [str(entry)]
            local_node = binary.with_name("node.exe")
            node = str(local_node) if local_node.is_file() else shutil.which("node.exe")
            if node:
                return [node, str(entry)]
    raise ValueError(f"{binary} is a batch launcher; set {worker.upper()}_BIN to the native executable")
