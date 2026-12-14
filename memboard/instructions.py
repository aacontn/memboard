"""Current state of coding agent instruction files on this machine: which files each agent loads, where
they point, how much they weigh, and what sections or imports they contain. Read-only."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

# Maximum `@import` hops followed when an agent spec does not specify `"hops"`.
MAX_HOPS = 4

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_IMPORT_RE = re.compile(r"(?:^|(?<=[\s(\[]))@([^\s`\])]+)")
_VAR_RE = re.compile(r"^\$\{(\w+):([^}]*)\}(.*)$")
_LOOKS_LIKE_PATH_RE = re.compile(r"^(~[/\\]|\.{1,2}[/\\]|[/\\])|\.(md|markdown|txt|mdc)$", re.IGNORECASE)


@dataclass
class Section:
    title: str
    level: int
    bytes: int


@dataclass
class InstructionFile:
    """An instruction file as inspected on disk."""
    path: str                                              # path as looked up by the agent
    exists: bool = False
    symlink_to: str = ""                                   # symlink target if `path` is a symlink
    real: str = ""                                         # resolved target path when the file exists
    bytes: int = 0
    lines: int = 0
    digest: str = ""
    pointer_only: bool = False                             # no own prose: only `@path` imports
    imports: List[str] = field(default_factory=list)
    broken_imports: List[str] = field(default_factory=list)
    sections: List[Section] = field(default_factory=list)
    paragraphs: List[str] = field(default_factory=list)    # digests of long paragraphs (>= 120 chars)


@dataclass
class AgentLoad:
    """Everything an agent ends up reading in a scope: loaded files in order (including imports)."""
    files: List[InstructionFile] = field(default_factory=list)
    bytes: int = 0
    missing: List[str] = field(default_factory=list)       # candidate files checked when nothing was found


@dataclass
class AgentState:
    id: str
    name: str
    installed: bool
    detected_by: List[str]
    personal: AgentLoad
    max_bytes: Optional[int] = None                        # total byte cap across all loaded instruction files
    doc_url: str = ""
    max_file_bytes: Optional[int] = None                   # per-file byte cap


@dataclass
class ProjectState:
    name: str
    path: str
    real: str
    files: Dict[str, InstructionFile]                      # instruction files found at project root, by relative name
    loads: Dict[str, AgentLoad]                            # per installed agent: what it would load here


@dataclass
class ScanResult:
    agents: List[AgentState]
    projects: List[ProjectState]
    specs: List[dict] = field(default_factory=list)        # catalog entries adjusted with user agent settings


def catalog(path: Optional[Path] = None) -> List[dict]:
    """Return the built-in catalog of coding agents and how each loads instruction files."""
    path = path or Path(__file__).with_name("agents.json")
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return data.get("agents") or data.get("agentes") or []


def _expand(raw_path: str, home: Path, env: Optional[Dict[str, str]] = None) -> Path:
    """Expand leading `${VAR:default}` against `env` and leading `~` against `home`."""
    env_map = {} if env is None else env
    var_match = _VAR_RE.match(raw_path)
    if var_match:
        raw_path = (env_map.get(var_match.group(1)) or var_match.group(2)) + var_match.group(3)
    if raw_path == "~":
        return home
    if raw_path.startswith("~/") or raw_path.startswith("~\\"):
        return home / raw_path[2:]
    return Path(raw_path)


expand_path = _expand


def _setting_value(path: Path, key: str):
    """Read a single configuration key from an agent's JSON or top-level TOML config file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if path.suffix == ".json":
        try:
            val = json.loads(text)
        except ValueError:
            return None
        for part in key.split("."):
            val = val.get(part) if isinstance(val, dict) else None
        return val
    # TOML: only top-level scalar/array assignments before the first `[table]` header.
    for line in text.splitlines():
        if line.lstrip().startswith("["):
            break
        matched = re.match(r"^\s*%s\s*=\s*(.+?)\s*(#.*)?$" % re.escape(key), line)
        if matched:
            try:
                return json.loads(matched.group(1))
            except ValueError:
                return None
    return None


def _normalize_scope_dict(raw: Optional[dict]) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = dict(raw)
    if "files" not in out and "archivos" in out:
        out["files"] = out["archivos"]
    if "fallback" not in out and "si_no_hay" in out:
        out["fallback"] = out["si_no_hay"]
    if "folders" not in out and "carpetas" in out:
        out["folders"] = out["carpetas"]
    if "mode" not in out and "modo" in out:
        out["mode"] = "first" if out["modo"] == "primero" else out["modo"]
    elif out.get("mode") == "primero":
        out["mode"] = "first"
    if "create" not in out and "crear" in out:
        out["create"] = out["crear"]
    return out


def _normalize_spec(raw: dict) -> dict:
    spec = json.loads(json.dumps(raw))
    if "name" not in spec and "nombre" in spec:
        spec["name"] = spec["nombre"]
    if "signals" not in spec and "senales" in spec:
        spec["signals"] = spec["senales"]
    if "programs" not in spec and "programas" in spec:
        spec["programs"] = spec["programas"]
    if "personal" in spec:
        spec["personal"] = _normalize_scope_dict(spec.get("personal"))
    if "project" not in spec and "proyecto" in spec:
        spec["project"] = _normalize_scope_dict(spec.get("proyecto"))
    elif "project" in spec:
        spec["project"] = _normalize_scope_dict(spec.get("project"))
    if "imports" not in spec and "importa" in spec:
        spec["imports"] = spec["importa"]
    if "hops" not in spec and "saltos" in spec:
        spec["hops"] = spec["saltos"]
    if "recommended_lines" not in spec and "lineas_recomendadas" in spec:
        spec["recommended_lines"] = spec["lineas_recomendadas"]
    if "max_bytes" not in spec and "tope_bytes" in spec:
        spec["max_bytes"] = spec["tope_bytes"]
    if "max_file_bytes" not in spec and "tope_archivo_bytes" in spec:
        spec["max_file_bytes"] = spec["tope_archivo_bytes"]
    if "if_unread" not in spec and "si_no_lee" in spec:
        spec["if_unread"] = spec["si_no_lee"]
    if "doc_url" not in spec and "fuente" in spec:
        spec["doc_url"] = spec["fuente"]
    if "settings" not in spec and "ajustes" in spec:
        old_s = spec["ajustes"] or {}
        spec["settings"] = {
            k: v
            for k, v in (
                ("file", old_s.get("archivo")),
                ("max_key", old_s.get("tope")),
                ("fallbacks_key", old_s.get("respaldos")),
                ("filenames_key", old_s.get("nombres")),
            )
            if v is not None
        }
    return spec


def with_settings(specs: List[dict], home: Path, env: Optional[Dict[str, str]] = None) -> List[dict]:
    """Return agent specs adjusted with any local user overrides (custom filenames or byte limits)."""
    env_map = dict(os.environ) if env is None else env
    out: List[dict] = []
    for raw_spec in specs:
        spec = _normalize_spec(raw_spec)
        settings = spec.get("settings") or {}
        if settings and settings.get("file"):
            cfg_path = _expand(settings["file"], home, env_map)
            filenames_key = settings.get("filenames_key")
            names = _setting_value(cfg_path, filenames_key) if filenames_key else None
            if isinstance(names, str):
                names = [names]
            if isinstance(names, list) and names:
                names = [str(n) for n in names]
                old_files = (spec.get("personal") or {}).get("files") or []
                if old_files:
                    parent = old_files[0].rsplit("/", 1)[0]
                    spec["personal"]["files"] = [parent + "/" + n for n in names]
                spec.setdefault("project", {})["files"] = names
            max_key = settings.get("max_key")
            limit = _setting_value(cfg_path, max_key) if max_key else None
            if isinstance(limit, int) and not isinstance(limit, bool):
                spec["max_bytes"] = limit
            fallbacks_key = settings.get("fallbacks_key")
            fallbacks = _setting_value(cfg_path, fallbacks_key) if fallbacks_key else None
            if isinstance(fallbacks, list):
                spec.setdefault("project", {}).setdefault("files", []).extend(str(r) for r in fallbacks)
        out.append(spec)
    return out


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _strip_code_lines(text: str) -> List[str]:
    """Return lines with fenced code blocks and inline code spans blanked out."""
    lines: List[str] = []
    inside = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            inside = not inside
            lines.append("")
        elif inside:
            lines.append("")
        else:
            lines.append(_INLINE_CODE_RE.sub("", line))
    return lines


def read_file(path: Path, home: Path, follow_imports: bool = True) -> InstructionFile:
    """Inspect a single instruction file on disk without modifying anything."""
    path = Path(path)
    info = InstructionFile(path=str(path))
    if path.is_symlink():
        try:
            target = os.readlink(str(path))
            if os.name == "nt" and target.startswith("\\\\?\\"):
                target = target[4:]
            info.symlink_to = target
        except OSError:
            info.symlink_to = ""
    if not path.is_file():
        return info
    info.exists = True
    info.real = str(path.resolve())
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    info.bytes = len(raw)
    info.lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
    info.digest = _digest(text)

    cleaned = _strip_code_lines(text)
    has_own_prose = False
    current_section: Optional[Section] = None
    originals = text.splitlines()
    for original, line in zip(originals, cleaned):
        heading = _HEADING_RE.match(line)
        if heading and len(heading.group(1)) <= 2:
            current_section = Section(heading.group(2), len(heading.group(1)), 0)
            info.sections.append(current_section)
        if current_section is not None:
            current_section.bytes += len(original.encode("utf-8")) + 1
        remainder = line
        if follow_imports:
            for matched in _IMPORT_RE.finditer(line):
                written = matched.group(1).rstrip(".,;:")
                dest = _expand(written, home, {})
                if not dest.is_absolute():
                    dest = Path(info.real).parent / dest
                if dest.is_file():
                    info.imports.append(str(dest.resolve()))
                    remainder = remainder.replace("@" + matched.group(1), "")
                elif _LOOKS_LIKE_PATH_RE.search(written):
                    info.broken_imports.append(written)
                    remainder = remainder.replace("@" + matched.group(1), "")
        if remainder.strip():
            has_own_prose = True
    info.pointer_only = bool(info.imports) and not has_own_prose

    for paragraph in re.split(r"\n\s*\n", text):
        compact = " ".join(paragraph.split())
        if len(compact) >= 120 and not compact.startswith("```"):
            info.paragraphs.append(_digest(compact))
    return info


def _load_into(
    path: Path,
    home: Path,
    follow_imports: bool,
    max_hops: int,
    load: AgentLoad,
    seen: set,
    hop: int = 0,
) -> bool:
    """Append `path` and its transitive `@imports` into `load`. Return True if `path` exists."""
    info = read_file(path, home, follow_imports)
    if not info.exists:
        load.missing.append(str(path))
        return False
    if info.real in seen:
        return True
    seen.add(info.real)
    load.files.append(info)
    load.bytes += info.bytes
    if follow_imports and hop < max_hops:
        for imported in info.imports:
            _load_into(Path(imported), home, follow_imports, max_hops, load, seen, hop + 1)
    return True


def _load_for_scope(spec: dict, base: Optional[Path], home: Path, env: Dict[str, str], scope: str) -> AgentLoad:
    """Compute what `spec` loads in `scope` (`"personal"` or `"project"`)."""
    load = AgentLoad()
    seen: set = set()
    rules = _normalize_scope_dict(spec.get(scope))
    follow = bool(spec.get("imports"))
    hops = int(spec.get("hops", MAX_HOPS))

    def resolve_candidate(name: str) -> Path:
        expanded = _expand(name, home, env)
        return expanded if base is None or expanded.is_absolute() else base / expanded

    def load_batch(names: List[str], first_only: bool) -> bool:
        found = False
        for name in names:
            if _load_into(resolve_candidate(name), home, follow, hops, load, seen):
                found = True
                if first_only:
                    break
        return found

    found = load_batch(rules.get("files", []), rules.get("mode") == "first")
    if not found:
        found = load_batch(rules.get("fallback", []), True)
    for folder_name in rules.get("folders", []):
        folder = resolve_candidate(folder_name)
        if folder.is_dir():
            for md_path in sorted(folder.rglob("*.md")):
                found = _load_into(md_path, home, follow, hops, load, seen) or found
    if found:
        load.missing = []
    return load


def _installed(spec: dict, home: Path, env: Optional[Dict[str, str]] = None) -> List[str]:
    env_map = {} if env is None else env
    signals = spec.get("signals") if "signals" in spec else spec.get("senales", [])
    programs = spec.get("programs") if "programs" in spec else spec.get("programas", [])
    found = [str(_expand(s, home, env_map)) for s in signals if _expand(s, home, env_map).exists()]
    found += [p for p in programs if shutil.which(p, path=env_map.get("PATH"))]
    return found


installed_signals = _installed


def discover_projects(folders: List[Path]) -> List[Path]:
    """Treat each folder as a project if it has `.git` or root `.md` files; otherwise treat its non-hidden
    subdirectories as projects."""
    out: List[Path] = []
    for folder in folders:
        folder = Path(folder)
        if not folder.is_dir():
            continue
        if (folder / ".git").exists() or any(folder.glob("*.md")):
            out.append(folder)
            continue
        for child in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
            if child.is_dir() and not child.name.startswith("."):
                out.append(child)
    return out


def scan(
    home: Optional[Path] = None,
    folders: Optional[List[Path]] = None,
    env: Optional[Dict[str, str]] = None,
    specs: Optional[List[dict]] = None,
) -> ScanResult:
    """Scan installed coding agents, their global instruction files, and any given project folders."""
    home = home or Path.home()
    env_map = dict(os.environ) if env is None else env
    resolved_specs = with_settings(catalog() if specs is None else specs, home, env_map)

    agents: List[AgentState] = []
    for spec in resolved_specs:
        detected_by = _installed(spec, home, env_map)
        agents.append(
            AgentState(
                id=spec["id"],
                name=spec["name"],
                installed=bool(detected_by),
                detected_by=detected_by,
                personal=_load_for_scope(spec, None, home, env_map, "personal"),
                max_bytes=spec.get("max_bytes"),
                doc_url=spec.get("doc_url", ""),
                max_file_bytes=spec.get("max_file_bytes"),
            )
        )

    candidate_names: List[str] = []
    for spec in resolved_specs:
        rules = spec.get("project") or {}
        for name in rules.get("files", []) + rules.get("fallback", []):
            if name not in candidate_names:
                candidate_names.append(name)

    projects: List[ProjectState] = []
    installed_specs = [s for s in resolved_specs if any(a.id == s["id"] and a.installed for a in agents)]
    for folder in discover_projects(folders or []):
        proj_files: Dict[str, InstructionFile] = {}
        for name in candidate_names:
            info = read_file(folder / name, home, True)
            if info.exists or info.symlink_to:
                proj_files[name] = info
        loads = {s["id"]: _load_for_scope(s, folder, home, env_map, "project") for s in installed_specs}
        projects.append(
            ProjectState(
                name=folder.name,
                path=str(folder),
                real=str(folder.resolve()),
                files=proj_files,
                loads=loads,
            )
        )
    return ScanResult(agents=agents, projects=projects, specs=resolved_specs)
