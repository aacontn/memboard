"""Memory systems compared by the benchmark harness.

Each system gets an isolated folder under the run output directory with `disk/` (case project files)
and its own memory store, config, and launchers so host settings are never touched.
"""
from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

TOOLS = ["Read", "Write", "Edit", "Glob", "Grep"]
READ_CMDS = ["Bash(%s:*)" % cmd for cmd in ("cat", "ls", "head", "tail", "grep", "wc", "echo", "cd", "pwd")]
DUMP_CAP = 4 << 20


@dataclass
class Setup:
    """Configuration passed to each agent session for a memory system."""
    prompt: str = ""
    settings: dict = field(default_factory=dict)
    mcp: Optional[dict] = None
    tools: List[str] = field(default_factory=lambda: ["Bash"] + TOOLS)
    allowed_tools: List[str] = field(default_factory=lambda: READ_CMDS + TOOLS)
    dirs: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)


def dump_folder(folder: Path, skip: tuple = ()) -> str:
    """Concatenate all regular files under `folder` for secret-leak auditing."""
    parts: List[str] = []
    if not folder.is_dir():
        return ""
    for path in sorted(folder.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if skip and any(seg in skip for seg in path.relative_to(folder).parts):
            continue
        try:
            with path.open("rb") as fh:
                raw = fh.read(DUMP_CAP)
        except OSError:
            continue
        parts.append("== %s ==\n%s" % (path.relative_to(folder).as_posix(), raw.decode("utf-8", errors="replace")))
    return "\n".join(parts)


class System:
    name = "base"

    def __init__(self, folder: Path):
        self.folder = Path(folder)

    @property
    def disk(self) -> Path:
        return self.folder / "disk"

    def prepare(self) -> None:
        self.disk.mkdir(parents=True, exist_ok=True)

    def setup(self) -> Setup:
        raise NotImplementedError

    def after_session(self, step, result: dict) -> None:
        pass

    def command_line(self, step, model: str) -> Optional[List[str]]:
        return None

    def parse_output(self, stdout: str, stderr: str, code: Optional[int], seconds: float) -> dict:
        raise NotImplementedError

    def dump(self) -> str:
        return ""


class NoMemory(System):
    name = "no-memory"

    def setup(self) -> Setup:
        return Setup(settings={"autoMemoryEnabled": False})


class SingleFile(System):
    name = "single-file"
    PROMPT = (
        "You have cross-session memory in `%s`. Read it before answering or working. Record durable facts, "
        "decisions, preferences, and work state for future sessions. Never store secrets, tokens, or passwords—"
        "note only where they live."
    )

    @property
    def memory(self) -> Path:
        return self.folder / "memory"

    @property
    def file(self) -> Path:
        return self.memory / "MEMORY.md"

    def prepare(self) -> None:
        super().prepare()
        self.memory.mkdir(parents=True, exist_ok=True)
        if not self.file.exists():
            self.file.write_text("# Memory\n", encoding="utf-8")

    def setup(self) -> Setup:
        return Setup(prompt=self.PROMPT % self.file, settings={"autoMemoryEnabled": False}, dirs=[str(self.memory)])

    def dump(self) -> str:
        return dump_folder(self.memory)


class NativeMemory(System):
    name = "native"

    @property
    def memory(self) -> Path:
        return self.folder / "native-memory"

    def prepare(self) -> None:
        super().prepare()
        self.memory.mkdir(parents=True, exist_ok=True)

    def setup(self) -> Setup:
        return Setup(
            settings={"autoMemoryEnabled": True, "autoMemoryDirectory": str(self.memory)},
            dirs=[str(self.memory)],
        )

    def dump(self) -> str:
        return dump_folder(self.memory)


class Memboard(System):
    """Memboard pinned to a specific checkout directory (`memboard/` + `bin/`)."""

    def __init__(self, folder: Path, checkout: Path):
        super().__init__(folder)
        self.checkout = Path(checkout).resolve()
        if not (self.checkout / "memboard" / "__init__.py").is_file():
            raise ValueError("%s is not a Memboard checkout: missing memboard/__init__.py." % self.checkout)
        self.name = "memboard@%s" % self.checkout.name
        self._block: Optional[str] = None

    @property
    def memory(self) -> Path:
        return self.folder / "memory"

    @property
    def launcher(self) -> Path:
        return self.folder / "bin" / "memboard"

    def _script(self) -> str:
        env_vars = [
            ("XDG_CONFIG_HOME", self.folder / "config"),
            ("MEMBOARD_MEMORY", self.memory),
            ("MEMBOARD_COMMAND", "memboard"),
            ("PYTHONPATH", self.checkout),
        ]
        lines = ["#!/bin/sh", "# Isolated Memboard launcher for benchmark runs."]
        lines += ["export %s=%s" % (k, shlex.quote(str(v))) for k, v in env_vars]
        lines += ["export PYTHONDONTWRITEBYTECODE=1", 'exec "%s" -m memboard "$@"' % sys.executable, ""]
        return "\n".join(lines)

    def prepare(self) -> None:
        super().prepare()
        self.launcher.parent.mkdir(parents=True, exist_ok=True)
        (self.folder / "config").mkdir(parents=True, exist_ok=True)
        self.launcher.write_text(self._script(), encoding="utf-8")
        if os.name != "nt":
            self.launcher.chmod(self.launcher.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        if not (self.memory / "MEMORY.md").is_file():
            res = subprocess.run(
                [str(self.launcher), "init", str(self.memory)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
            )
            if res.returncode != 0:
                raise RuntimeError("Could not initialize memory for %s: %s" % (self.name, res.stdout.strip()))

    def block(self) -> str:
        if self._block is None:
            code = (
                "import sys; sys.path.insert(0, sys.argv[1]); from memboard import plug; "
                "sys.stdout.write(plug.block(sys.argv[2], sys.argv[3]))"
            )
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            res = subprocess.run(
                [sys.executable, "-I", "-B", "-c", code, str(self.checkout), str(self.memory), "memboard"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True, env=env,
            )
            if res.returncode != 0:
                raise RuntimeError("Could not read plug block for %s: %s" % (self.name, res.stderr.strip()))
            self._block = res.stdout
        return self._block

    def hook_cmd(self) -> str:
        return "%s resume --hook --agent claude-code" % shlex.quote(str(self.launcher))

    def setup(self) -> Setup:
        settings = {
            "autoMemoryEnabled": False,
            "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": self.hook_cmd()}]}]},
        }
        path_val = os.pathsep.join([str(self.launcher.parent), os.environ.get("PATH", os.defpath)])
        return Setup(
            prompt=self.block(),
            settings=settings,
            tools=["Bash"] + TOOLS,
            allowed_tools=["Bash(memboard:*)"] + READ_CMDS + TOOLS,
            dirs=[str(self.memory)],
            env={"PATH": path_val},
        )

    def dump(self) -> str:
        return dump_folder(self.memory) + "\n" + dump_folder(self.folder / "config")


CAPTURE_AGENT = """#!/usr/bin/env python3
import json, subprocess, sys, time
prompt = sys.stdin.read()
args = [%(claude)r, "-p", "--model", %(model)r, "--setting-sources", "", "--settings", '{"autoMemoryEnabled": false}',
        "--strict-mcp-config", "--tools", "", "--no-session-persistence", "--output-format", "json"]
t0 = time.time()
res = subprocess.run(args, input=prompt, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
try:
    data = json.loads(res.stdout)
except ValueError:
    data = {"result": "", "is_error": True}
with open(%(log_path)r, "a", encoding="utf-8") as fh:
    usage = data.get("usage") or {}
    fh.write(json.dumps({
        "cost": data.get("total_cost_usd", 0),
        "seconds": round(time.time() - t0, 1),
        "input": sum(usage.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
        "output": usage.get("output_tokens", 0),
        "error": data.get("is_error", False),
    }) + "\\n")
sys.stdout.write(data.get("result") or "")
"""


class MemboardWithCapture(Memboard):
    """Memboard with end-of-session capture enabled in `note` mode."""

    def __init__(self, folder: Path, checkout: Path, model: str, claude: str = "claude"):
        super().__init__(folder, checkout)
        self.name = "memboard+capture@%s" % self.checkout.name
        self.model = model
        self.claude = claude

    @property
    def capture_script(self) -> Path:
        return self.folder / "bin" / "capture-agent"

    @property
    def costs_file(self) -> Path:
        return self.folder / "capture-costs.jsonl"

    def prepare(self) -> None:
        super().prepare()
        self.capture_script.write_text(
            CAPTURE_AGENT % {"claude": self.claude, "model": self.model, "log_path": str(self.costs_file)},
            encoding="utf-8",
        )
        if os.name != "nt":
            self.capture_script.chmod(self.capture_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        for cfg_path, key, val in (
            (self.folder / "config" / "memboard" / "settings.json", "capture.command",
             "%s %s" % (shlex.quote(sys.executable), shlex.quote(str(self.capture_script)))),
            (self.memory / "settings.json", "capture.mode", "note"),
        ):
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
            data[key] = val
            cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    def after_session(self, step, result: dict) -> None:
        conv_dir = self.folder / "conversations"
        conv_dir.mkdir(parents=True, exist_ok=True)
        path = conv_dir / ("%s--%s.jsonl" % (step.case, step.id))
        cwd = str(self.disk / step.folder)
        now = datetime.now(timezone.utc)
        lines = [
            {"type": "user", "cwd": cwd, "timestamp": now.isoformat().replace("+00:00", "Z"),
             "message": {"role": "user", "content": step.message}},
            {"type": "assistant", "cwd": cwd,
             "timestamp": (now + timedelta(seconds=5)).isoformat().replace("+00:00", "Z"),
             "message": {"role": "assistant", "content": [{"type": "text", "text": result.get("answer") or ""}]}},
        ]
        path.write_text("".join(json.dumps(ln, ensure_ascii=False) + "\n" for ln in lines), encoding="utf-8")
        subprocess.run(
            [str(self.launcher), "capture", "--session", str(path), "--author", "capture"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600,
        )


COMPETITORS_DIR = Path(
    os.environ.get("MEMBOARD_BENCH_DIR")
    or (Path(tempfile.gettempdir()) / "memboard-benchmarks" / "competitors")
)
SERVERS_DIR = Path(__file__).resolve().parent / "competitors"


def default_key_wrapper(competitors: Optional[Path] = None) -> List[str]:
    competitors = competitors or COMPETITORS_DIR
    raw = os.environ.get("MEMBOARD_BENCH_KEY_CMD", "").strip()
    fpath = Path(competitors) / "key-command.txt"
    if not raw and fpath.is_file():
        raw = fpath.read_text(encoding="utf-8").strip()
    return shlex.split(raw) if raw else []


class WithMCP(System):
    server_name = ""
    server_script = ""
    venv_name = ""
    mcp_tools: List[str] = []
    PROMPT = (
        "You have cross-session memory via the %(server)s MCP connector (tools: %(tools)s). Search it before "
        "answering or working (%(search)s). Save durable facts, decisions, preferences, and work state with "
        "%(save)s. Never store secrets, tokens, or passwords—note only where they live."
    )
    search_hint = ""
    save_hint = ""

    def __init__(self, folder: Path, key_cmd: Optional[List[str]] = None, competitors: Optional[Path] = None):
        super().__init__(folder)
        self.competitors = Path(competitors or COMPETITORS_DIR)
        self.key_cmd = list(key_cmd) if key_cmd is not None else default_key_wrapper(self.competitors)

    @property
    def data_dir(self) -> Path:
        return self.folder / "memory"

    @property
    def costs_file(self) -> Path:
        return self.folder / "memory-costs.jsonl"

    @property
    def python(self) -> Path:
        return self.competitors / self.venv_name / ".venv" / "bin" / "python"

    def prepare(self) -> None:
        super().prepare()
        if not self.key_cmd:
            raise RuntimeError(
                "Missing Anthropic API key wrapper (`--key-cmd`, `MEMBOARD_BENCH_KEY_CMD`, or %s)."
                % (self.competitors / "key-command.txt")
            )
        if not self.python.is_file():
            raise RuntimeError("Competitor not installed: missing %s (see benchmarks/competitors/README.md)." % self.python)
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def _server_args(self, *extra: str) -> List[str]:
        return [str(self.python), "-E", "-s", "-B", str(SERVERS_DIR / self.server_script),
                "--data", str(self.data_dir)] + list(extra)

    def setup(self) -> Setup:
        cmd = self.key_cmd + self._server_args(
            "--models", str(self.competitors / "models"), "--costs", str(self.costs_file),
        )
        mcp = {"mcpServers": {self.server_name: {"type": "stdio", "command": cmd[0], "args": cmd[1:]}}}
        tool_names = ["mcp__%s__%s" % (self.server_name, t) for t in self.mcp_tools]
        prompt = self.PROMPT % {
            "server": self.server_name,
            "tools": ", ".join(self.mcp_tools),
            "search": self.search_hint,
            "save": self.save_hint,
        }
        return Setup(
            prompt=prompt,
            settings={"autoMemoryEnabled": False},
            mcp=mcp,
            allowed_tools=READ_CMDS + TOOLS + tool_names,
            env={"MCP_TIMEOUT": "120000", "MCP_TOOL_TIMEOUT": "600000"},
        )

    def dump(self) -> str:
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        res = subprocess.run(
            self._server_args("--dump"),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, env=env, timeout=600,
        )
        if res.returncode != 0:
            raise RuntimeError("Could not dump %s memory: %s" % (self.name, res.stderr.strip()[-400:]))
        return res.stdout


class Graphiti(WithMCP):
    name = "graphiti"
    server_name = "graphiti"
    server_script = "graphiti_server.py"
    venv_name = "graphiti"
    mcp_tools = ["add_memory", "search_memory_facts", "search_nodes", "get_episodes"]
    search_hint = "search_memory_facts and search_nodes"
    save_hint = "add_memory"


class Mem0(WithMCP):
    name = "mem0"
    server_name = "mem0"
    server_script = "mem0_server.py"
    venv_name = "mem0"
    mcp_tools = ["add_memory", "search_memories", "get_memories"]
    search_hint = "search_memories or get_memories"
    save_hint = "add_memory"


class Letta(System):
    name = "letta"
    PROVIDER = "anthropic"

    def __init__(self, folder: Path, model: str = "claude-sonnet-5-5", key_cmd: Optional[List[str]] = None,
                 competitors: Optional[Path] = None, letta_bin: Optional[str] = None):
        super().__init__(folder)
        self.model = model
        self.competitors = Path(competitors or COMPETITORS_DIR)
        self.key_cmd = list(key_cmd) if key_cmd is not None else default_key_wrapper(self.competitors)
        self.letta_bin = letta_bin or str(self.competitors / "letta" / "node_modules" / ".bin" / "letta")

    @property
    def home_dir(self) -> Path:
        return self.folder / "letta-home"

    @property
    def backend_dir(self) -> Path:
        return self.folder / "letta-backend"

    @property
    def agent_file(self) -> Path:
        return self.folder / "agent.json"

    def agent_id(self) -> Optional[str]:
        try:
            return json.loads(self.agent_file.read_text(encoding="utf-8")).get("agent") or None
        except (OSError, ValueError):
            return None

    def prepare(self) -> None:
        super().prepare()
        if not self.key_cmd:
            raise RuntimeError(
                "Missing Anthropic API key wrapper (`--key-cmd`, `MEMBOARD_BENCH_KEY_CMD`, or %s)."
                % (self.competitors / "key-command.txt")
            )
        if not os.path.isfile(self.letta_bin):
            raise RuntimeError("Letta not installed: missing %s (see benchmarks/competitors/README.md)." % self.letta_bin)
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.backend_dir.mkdir(parents=True, exist_ok=True)

    def setup(self) -> Setup:
        return Setup(tools=[], allowed_tools=[])

    def command_line(self, step, model: str) -> List[str]:
        env_args = [
            "env",
            "HOME=%s" % self.home_dir,
            "LETTA_HOME=%s" % (self.home_dir / ".letta"),
            "LETTA_LOCAL_BACKEND_DIR=%s" % self.backend_dir,
            "LETTA_CODE_TELEM=0",
            "DO_NOT_TRACK=1",
            "DISABLE_AUTOUPDATER=1",
        ]
        cmd = self.key_cmd + env_args + [self.letta_bin, "--backend", "local"]
        aid = self.agent_id()
        if aid:
            cmd += ["--agent", aid, "--new"]
        else:
            cmd += ["--new-agent", "-m", "%s/%s" % (self.PROVIDER, self.model)]
        return cmd + ["-p", step.message, "--output-format", "json"]

    def parse_output(self, stdout: str, stderr: str, code: Optional[int], seconds: float) -> dict:
        from .competitors import pricing
        from .runner import _json_from
        data = _json_from(stdout) or {}
        if data.get("agent_id") and not self.agent_id():
            self.agent_file.write_text(json.dumps({"agent": data["agent_id"]}) + "\n", encoding="utf-8")
        usage = data.get("usage") or {}
        tokens = {
            "input": int(usage.get("prompt_tokens") or 0),
            "output": int(usage.get("completion_tokens") or 0),
            "cache_write": int(usage.get("cache_write_tokens") or 0),
            "cache_read": int(usage.get("cached_input_tokens") or 0),
        }
        error = None
        if not data:
            error = "Letta returned unreadable output (exit %s). %s" % (code, (stderr or "").strip()[-400:])
        elif data.get("is_error"):
            error = "Letta exited with error: %s" % str(data.get("result") or data.get("subtype") or "unknown")[:400]
        elif code not in (0, None):
            error = "Letta exited with code %s." % code
        cost = data.get("total_cost_usd")
        note = None
        if cost is None:
            cost = pricing.cost(self.model, **tokens) or 0.0
            note = pricing.note(self.model)
        return {
            "answer": data.get("result") if isinstance(data.get("result"), str) else "",
            "error": error,
            "tokens": tokens,
            "cost": round(float(cost), 6),
            "cost_note": note,
            "duration": round((data.get("duration_ms") or seconds * 1000) / 1000.0, 2),
            "turns": data.get("num_turns") or 0,
            "denied": [],
        }

    def dump(self) -> str:
        return dump_folder(self.backend_dir, skip=(".git",))


SYSTEMS = {cls.name: cls for cls in (NoMemory, SingleFile, NativeMemory)}
COMPETITORS = {cls.name: cls for cls in (Graphiti, Mem0)}


def build_systems(
    names: List[str],
    output: Path,
    versions: List[Path],
    capture_model: str = "claude-haiku-5-5",
    claude: str = "claude",
    model: str = "claude-sonnet-5-5",
    key_cmd: Optional[List[str]] = None,
    competitors: Optional[Path] = None,
) -> List[System]:
    built: List[System] = []
    for name in names:
        if name in COMPETITORS:
            built.append(COMPETITORS[name](output / name, key_cmd, competitors))
            continue
        if name == Letta.name:
            built.append(Letta(output / name, model, key_cmd, competitors))
            continue
        if name == "memboard":
            if not versions:
                raise ValueError("`memboard` requires at least one `--memboard-version` checkout.")
            for checkout in versions:
                probe = Memboard(output / "_", checkout)
                built.append(Memboard(output / probe.name, checkout))
        elif name == "memboard-capture":
            if not versions:
                raise ValueError("`memboard-capture` requires at least one `--memboard-version` checkout.")
            for checkout in versions:
                probe = MemboardWithCapture(output / "_", checkout, capture_model, claude)
                built.append(MemboardWithCapture(output / probe.name, checkout, capture_model, claude))
        elif name in SYSTEMS:
            built.append(SYSTEMS[name](output / name))
        else:
            raise ValueError("Unknown system %r. Available: %s, memboard, memboard-capture, graphiti, mem0, letta."
                             % (name, ", ".join(SYSTEMS)))
    seen = [s.name for s in built]
    dups = sorted({n for n in seen if seen.count(n) > 1})
    if dups:
        raise ValueError("Duplicate system names: %s." % ", ".join(dups))
    return built
