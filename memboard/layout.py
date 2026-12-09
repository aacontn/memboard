"""On-disk layout of a Memboard memory folder, with read-time compatibility for legacy Spanish memories.

New memories use English filenames and JSON keys (`MEMORY.md`, `index.md`, `pages/`, `log.md`, `sources.md`,
`proposals/`, `history/`, `handoffs/`, `origins/`, `plugs/`, `settings.json`, `.local/`).
An existing Spanish memory (such as `~/Memboard` with `MEMORIA.md`, `indice.md`, and `paginas/`) keeps working
in place without migrating or renaming files.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

RULES_FILE = "MEMORY.md"
LEGACY_RULES_FILE = "MEMORIA.md"

INDEX_FILE = "index.md"
LEGACY_INDEX_FILE = "indice.md"

PAGES_DIR = "pages"
LEGACY_PAGES_DIR = "paginas"

LOG_FILE = "log.md"
LEGACY_LOG_FILE = "bitacora.md"

SOURCES_FILE = "sources.md"
LEGACY_SOURCES_FILE = "fuentes.md"

SETTINGS_FILE = "settings.json"
LEGACY_SETTINGS_FILE = "ajustes.json"

PROPOSALS_DIR = "proposals"
LEGACY_PROPOSALS_DIR = "propuestas"

HISTORY_DIR = "history"
LEGACY_HISTORY_DIR = "historial"

HANDOFFS_DIR = "handoffs"
LEGACY_HANDOFFS_DIR = "traspasos"

ORIGINS_DIR = "origins"
LEGACY_ORIGINS_DIR = "origenes"

PLUGS_DIR = "plugs"
LEGACY_PLUGS_DIR = "enchufes"

LOCAL_DIR = ".local"
LEGACY_LOCAL_DIR = ".equipo"

SHARED_REPLICA_MARKER = "memboard-sync.json"
LEGACY_SHARED_REPLICA_MARKER = "memboard-copia.json"


def is_legacy_memory(memory: Path) -> bool:
    """True when `memory` uses the pre-OSS Spanish directory/file names and has no `MEMORY.md`."""
    memory = Path(memory)
    if (memory / RULES_FILE).is_file():
        return False
    if (memory / LEGACY_RULES_FILE).is_file():
        return True
    if (memory / PAGES_DIR).is_dir():
        return False
    return (memory / LEGACY_PAGES_DIR).is_dir() or (memory / LEGACY_INDEX_FILE).is_file()


def resolve(memory: Path, english: str, legacy: str) -> Path:
    """Return the active path inside `memory`, preferring whichever already exists (English first)."""
    memory = Path(memory)
    en_path = memory / english
    if en_path.exists():
        return en_path
    es_path = memory / legacy
    if es_path.exists():
        return es_path
    return es_path if is_legacy_memory(memory) else en_path


def rules_path(memory: Path) -> Path:
    return resolve(memory, RULES_FILE, LEGACY_RULES_FILE)


def index_path(memory: Path) -> Path:
    return resolve(memory, INDEX_FILE, LEGACY_INDEX_FILE)


def pages_dir(memory: Path) -> Path:
    return resolve(memory, PAGES_DIR, LEGACY_PAGES_DIR)


def log_path(memory: Path) -> Path:
    return resolve(memory, LOG_FILE, LEGACY_LOG_FILE)


def sources_path(memory: Path) -> Path:
    return resolve(memory, SOURCES_FILE, LEGACY_SOURCES_FILE)


def settings_path(memory: Path) -> Path:
    return resolve(memory, SETTINGS_FILE, LEGACY_SETTINGS_FILE)


def proposals_dir(memory: Path) -> Path:
    return resolve(memory, PROPOSALS_DIR, LEGACY_PROPOSALS_DIR)


def reviews_log_path(memory: Path) -> Path:
    folder = proposals_dir(memory)
    en = folder / "reviews.jsonl"
    es = folder / "revisiones.jsonl"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_PROPOSALS_DIR else en


def sessions_state_path(memory: Path) -> Path:
    folder = proposals_dir(memory)
    en = folder / "sessions.json"
    es = folder / "sesiones.json"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_PROPOSALS_DIR else en


def history_dir(memory: Path) -> Path:
    return resolve(memory, HISTORY_DIR, LEGACY_HISTORY_DIR)


def history_log_path(memory: Path) -> Path:
    folder = history_dir(memory)
    en = folder / "log.jsonl"
    es = folder / "registro.jsonl"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_HISTORY_DIR else en


def history_objects_dir(memory: Path) -> Path:
    folder = history_dir(memory)
    en = folder / "objects"
    es = folder / "objetos"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_HISTORY_DIR else en


def history_snapshot_path(memory: Path) -> Path:
    folder = history_dir(memory)
    en = folder / "snapshot"
    es = folder / "foto"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_HISTORY_DIR else en


def history_seen_path(memory: Path) -> Path:
    folder = history_dir(memory)
    en = folder / "seen.json"
    es = folder / "visto.json"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_HISTORY_DIR else en


def history_lock_path(memory: Path) -> Path:
    folder = history_dir(memory)
    return folder / (".candado" if folder.name == LEGACY_HISTORY_DIR else ".lock")


def handoffs_dir(memory: Path) -> Path:
    return resolve(memory, HANDOFFS_DIR, LEGACY_HANDOFFS_DIR)


def origins_dir(memory: Path) -> Path:
    return resolve(memory, ORIGINS_DIR, LEGACY_ORIGINS_DIR)


def plugs_dir(memory: Path) -> Path:
    return resolve(memory, PLUGS_DIR, LEGACY_PLUGS_DIR)


def plugs_log_path(memory: Path) -> Path:
    folder = plugs_dir(memory)
    en = folder / "log.json"
    es = folder / "registro.json"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_PLUGS_DIR else en


def plugs_shortened_path(memory: Path) -> Path:
    folder = plugs_dir(memory)
    en = folder / "shortened.json"
    es = folder / "acortados.json"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_PLUGS_DIR else en


def local_dir(memory: Path) -> Path:
    return resolve(memory, LOCAL_DIR, LEGACY_LOCAL_DIR)


def local_sync_path(memory: Path) -> Path:
    folder = local_dir(memory)
    en = folder / "sync.json"
    es = folder / "copia.json"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_LOCAL_DIR else en


def local_captures_path(memory: Path) -> Path:
    folder = local_dir(memory)
    en = folder / "captures.json"
    es = folder / "capturas.json"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_LOCAL_DIR else en


def local_capture_log_path(memory: Path) -> Path:
    folder = local_dir(memory)
    en = folder / "capture.log"
    es = folder / "captura.log"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_LOCAL_DIR else en


def local_capture_lock_path(memory: Path) -> Path:
    folder = local_dir(memory)
    return folder / ("captura.candado" if folder.name == LEGACY_LOCAL_DIR else "capture.lock")


def proposals_lock_path(memory: Path) -> Path:
    folder = local_dir(memory)
    return folder / ("propuestas.candado" if folder.name == LEGACY_LOCAL_DIR else "proposals.lock")


def local_shorten_dir(memory: Path) -> Path:
    folder = local_dir(memory)
    en = folder / "shorten"
    es = folder / "acortar"
    if en.exists():
        return en
    if es.exists():
        return es
    return es if folder.name == LEGACY_LOCAL_DIR else en


# --- Legacy Spanish JSON / JSONL record normalizers ---

_HISTORY_ACTION_MAP = {
    "foto": "snapshot",
    "anotar": "note",
    "corregir": "edit",
    "agregar": "append",
    "deshacer": "undo",
    "recoger": "collect",
    "actualizar": "update",
    "cambiar": "replace",
    "sueno": "review",
    "aceptar": "accept",
    "rechazar": "reject",
    "sincronizar": "sync",
}

_HISTORY_KEY_MAP = {
    "cuando": "when",
    "orden": "action",
    "firma": "author",
    "pagina": "page",
    "titulo": "title",
    "antes": "before",
    "despues": "after",
    "indice_antes": "index_before",
    "indice_despues": "index_after",
    "porque": "why",
    "pedido": "requested",
    "tachadas": "redacted",
    "deshace": "undoes",
}

_PROPOSAL_KIND_MAP = {
    "repetido": "duplicate",
    "contradice": "contradiction",
    "vencido": "outdated",
    "falta": "missing",
    "orden": "cleanup",
    "otro": "other",
}

_PROPOSAL_STATUS_MAP = {
    "pendiente": "pending",
    "aceptada": "accepted",
    "rechazada": "rejected",
    "vencida": "stale",
}

_CHANGE_ACTION_MAP = {
    "escribir": "write",
    "agregar": "append",
}


def normalize_action_name(action: str) -> str:
    return _HISTORY_ACTION_MAP.get(action, action)


def normalize_history_entry(raw: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, val in raw.items():
        mapped = _HISTORY_KEY_MAP.get(key, key)
        if mapped not in out or key == mapped:
            out[mapped] = val
    if isinstance(out.get("action"), str):
        out["action"] = _HISTORY_ACTION_MAP.get(out["action"], out["action"])
    return out


def normalize_change_dict(raw: Dict[str, Any]) -> Dict[str, Any]:
    key_map = {
        "accion": "action",
        "pagina": "page",
        "texto": "text",
        "cuerpo": "body",
        "agregar": "append",
        "resumen": "summary",
        "lugares": "locations",
        "alias": "aliases",
        "seccion": "section",
        "vencida_por": "superseded_by",
        "vencida-por": "superseded_by",
        "cambia": "replace",
        "por": "with_line",
        "with": "with_line",
        "hasta": "until",
    }
    out: Dict[str, Any] = {}
    for k, v in raw.items():
        mk = key_map.get(k, k)
        if mk not in out or k == mk:
            out[mk] = v
    if isinstance(out.get("action"), str):
        out["action"] = _CHANGE_ACTION_MAP.get(out["action"], out["action"])
    return out


def normalize_proposal_dict(raw: Dict[str, Any]) -> Dict[str, Any]:
    key_map = {
        "cuando": "when",
        "de": "from",
        "tipo": "kind",
        "titulo": "title",
        "porque": "why",
        "paginas": "pages",
        "cambios": "changes",
        "huellas": "digests",
        "clave": "key",
        "estado": "status",
        "resuelta": "resolved",
        "opciones": "options",
        "choca": "conflicts",
    }
    out: Dict[str, Any] = {}
    for k, v in raw.items():
        mk = key_map.get(k, k)
        if mk not in out or k == mk:
            out[mk] = v
    if isinstance(out.get("kind"), str):
        out["kind"] = _PROPOSAL_KIND_MAP.get(out["kind"], out["kind"])
    if isinstance(out.get("status"), str):
        out["status"] = _PROPOSAL_STATUS_MAP.get(out["status"], out["status"])
    if isinstance(out.get("changes"), list):
        out["changes"] = [normalize_change_dict(c) if isinstance(c, dict) else c for c in out["changes"]]
    if isinstance(out.get("options"), list):
        norm_opts = []
        for opt in out["options"]:
            if isinstance(opt, dict):
                o2: Dict[str, Any] = {}
                for ok, ov in opt.items():
                    mok = {"nombre": "label", "cambios": "changes"}.get(ok, ok)
                    if mok not in o2 or ok == mok:
                        o2[mok] = ov
                if isinstance(o2.get("changes"), list):
                    o2["changes"] = [normalize_change_dict(c) if isinstance(c, dict) else c for c in o2["changes"]]
                norm_opts.append(o2)
            else:
                norm_opts.append(opt)
        out["options"] = norm_opts
    if isinstance(out.get("resolved"), dict):
        res = out["resolved"]
        r2: Dict[str, Any] = {}
        for rk, rv in res.items():
            mrk = {"cuando": "when", "por": "by", "nota": "note"}.get(rk, rk)
            if mrk not in r2 or rk == mrk:
                r2[mrk] = rv
        out["resolved"] = r2
    return out


def normalize_handoff_entry(raw: Dict[str, Any]) -> Dict[str, Any]:
    key_map = {
        "cuando": "when",
        "firma": "author",
        "trabajo": "work",
        "texto": "text",
        "carpeta": "folder",
        "tipo": "kind",
        "nota": "note",
    }
    out: Dict[str, Any] = {}
    for k, v in raw.items():
        mk = key_map.get(k, k)
        if mk not in out or k == mk:
            out[mk] = v
    if out.get("kind") == "cierre":
        out["kind"] = "closed"
    return out


def normalize_seen_dict(raw: Dict[str, Any]) -> Dict[str, Any]:
    key_map = {"cuando": "when", "por": "by", "ultimo_id": "last_id"}
    out: Dict[str, Any] = {}
    for k, v in raw.items():
        mk = key_map.get(k, k)
        if mk not in out or k == mk:
            out[mk] = v
    return out


def normalize_plug_entry(raw: Dict[str, Any]) -> Dict[str, Any]:
    key_map = {"archivo": "file", "cuando": "when", "accion": "action", "copia": "backup"}
    out: Dict[str, Any] = {}
    for k, v in raw.items():
        mk = key_map.get(k, k)
        if mk not in out or k == mk:
            out[mk] = v
    return out
