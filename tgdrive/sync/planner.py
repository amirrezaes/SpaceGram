"""Three-tree sync planner (Local, Remote, Synced) — pure functions, no I/O.

Ported from the desktop engine's decision table. The Synced tree is the safety
anchor: a path changed on both sides becomes a conflict, never an overwrite.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field

DEFAULT_IGNORES = [".git/", "node_modules/", ".DS_Store", "Thumbs.db", "desktop.ini", "@eaDir/", "#recycle/"]
TEMP_SUFFIXES = (".td-sync-tmp", ".tdpart")
MAX_FILE_BYTES = 2_000_000_000
WINDOWS_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", re.I)


@dataclass
class LocalEntry:
    path: str
    hash: str
    size: int
    mtime: int


@dataclass
class RemoteEntry:
    path: str
    hash: str  # fingerprint, never comparable with local sha256
    size: int
    message_id: int
    modified_at: int


@dataclass
class SyncedEntry:
    path: str
    local_hash: str | None
    remote_hash: str | None
    size: int
    message_id: int | None
    status: str


@dataclass
class Op:
    action: str  # upload|download|delete_local|delete_remote|conflict|skip
    path: str
    local: LocalEntry | None = None
    remote: RemoteEntry | None = None
    synced: SyncedEntry | None = None
    expected_local_hash: str | None = None
    keep_both: bool = False
    detail: str = ""


@dataclass
class Preferences:
    ignore_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORES))
    propagate_deletions: bool = False
    pause_on_conflicts: bool = True
    adopt_matching_files: bool = False

    @classmethod
    def from_dict(cls, d: dict | None) -> "Preferences":
        d = d or {}
        return cls(ignore_patterns=validate_patterns(d.get("ignore_patterns", DEFAULT_IGNORES)),
                   propagate_deletions=bool(d.get("propagate_deletions", False)),
                   pause_on_conflicts=bool(d.get("pause_on_conflicts", True)),
                   adopt_matching_files=bool(d.get("adopt_matching_files", False)))

    def to_dict(self) -> dict:
        return self.__dict__.copy()


class MassDeletion(Exception):
    pass


# --------------------------------------------------------------------------- paths


def safe_relative(path: str) -> bool:
    if not path or path.startswith("/") or "\\" in path or "\0" in path:
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def portable(path: str) -> bool:
    for part in path.split("/"):
        if not part or part.endswith((".", " ")) or any(c in '<>:"\\|?*' or ord(c) < 32 for c in part):
            return False
        if WINDOWS_RESERVED.match(part.split(".")[0]):
            return False
    return True


def validate_patterns(patterns: list[str]) -> list[str]:
    out = set()
    for p in patterns[:128]:
        p = p.strip()
        if not p:
            continue
        if len(p.encode()) > 256 or any(ord(c) < 32 for c in p) or p.startswith("/") or "\\" in p:
            raise ValueError(f"Invalid ignore pattern: {p!r}")
        if any(part in (".", "..") for part in p.rstrip("/").split("/")):
            raise ValueError(f"Invalid ignore pattern: {p!r}")
        out.add(p)
    return sorted(out)


def _match(pattern: str, value: str) -> bool:
    regex = re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".")
    return re.fullmatch(regex, value) is not None


def ignored(path: str, patterns: list[str]) -> bool:
    parts = path.split("/")
    for pat in patterns:
        if pat.endswith("/"):
            body = pat[:-1]
            for i in range(1, len(parts)):
                prefix = "/".join(parts[:i])
                if _match(body, prefix) or ("/" not in body and _match(body, parts[i - 1])):
                    return True
        elif _match(pat, path) or ("/" not in pat and _match(pat, parts[-1])):
            return True
    return False


def ignored_dir(rel_dir: str, patterns: list[str]) -> bool:
    return ignored(rel_dir + "/x", [p for p in patterns if p.endswith("/")])


# --------------------------------------------------------------------------- planner


def plan(local: dict[str, LocalEntry], remote: dict[str, RemoteEntry], synced: dict[str, SyncedEntry],
         direction: str, prefs: Preferences) -> list[Op]:
    ops: list[Op] = []
    for path in sorted(set(local) | set(remote) | set(synced)):
        L, R, S = local.get(path), remote.get(path), synced.get(path)
        op = _decide(path, L, R, S)
        if op is None:
            continue
        if not (S and S.status in ("keep_local", "keep_remote", "keep_both")):
            op = _apply_direction(op, direction)
        if op.action in ("delete_local", "delete_remote") and not prefs.propagate_deletions:
            op = Op("skip", path, L, R, S, detail="Deletion not propagated (enable 'propagate deletions')")
        ops.append(op)
    deletes = sum(o.action in ("delete_local", "delete_remote") for o in ops)
    if synced and deletes * 2 > len(synced):
        raise MassDeletion(f"mass deletion protection stopped {deletes} deletes across {len(synced)} synced files")
    return ops


def _decide(path, L, R, S) -> Op | None:
    if S and S.status == "keep_local":
        return Op("upload", path, L, R, S) if L else Op("conflict", path, L, R, S, detail="Local copy missing")
    if S and S.status == "keep_remote":
        return Op("download", path, L, R, S, expected_local_hash=L.hash if L else None) if R \
            else Op("conflict", path, L, R, S, detail="Remote copy missing")
    if S and S.status == "keep_both":
        if R:
            return Op("download", path, L, R, S, keep_both=L is not None)
        return Op("upload", path, L, R, S) if L else None
    if S and S.status == "conflict":
        return Op("conflict", path, L, R, S) if (L or R) else None

    if L and not R and not S:
        return Op("upload", path, L)
    if R and not L and not S:
        return Op("download", path, None, R)
    if L and R and not S:
        return Op("conflict", path, L, R, detail="Exists on both sides with no sync history")
    if L and not R and S:
        if S.remote_hash is None or S.remote_hash == "":
            if S.status == "skipped" and S.local_hash == L.hash:
                return Op("skip", path, L, None, S)
            return Op("upload", path, L, None, S)
        if S.local_hash != L.hash:
            return Op("conflict", path, L, None, S, detail="Changed locally but deleted remotely")
        return Op("delete_local", path, L, None, S, expected_local_hash=L.hash)
    if R and not L and S:
        if S.local_hash is None:
            return Op("download", path, None, R, S)
        if S.remote_hash != R.hash:
            return Op("conflict", path, None, R, S, detail="Changed remotely but deleted locally")
        return Op("delete_remote", path, None, R, S)
    if L and R and S:
        local_changed = S.local_hash != L.hash
        remote_changed = S.remote_hash != R.hash
        if not local_changed and not remote_changed:
            return Op("skip", path, L, R, S) if S.status != "synced" else None
        if local_changed and not remote_changed:
            return Op("upload", path, L, R, S)
        if remote_changed and not local_changed:
            return Op("download", path, L, R, S, expected_local_hash=L.hash)
        return Op("conflict", path, L, R, S, detail="Changed on both sides")
    return None


def _apply_direction(op: Op, direction: str) -> Op:
    if direction == "upload_only":
        if op.action == "delete_local":
            return Op("upload", op.path, op.local, op.remote, op.synced) if op.local else Op("skip", op.path)
        if op.action == "download":
            return Op("skip", op.path, op.local, op.remote, op.synced, detail="Upload-only mapping")
        if op.action == "conflict" and op.local and not op.remote:
            return Op("upload", op.path, op.local, None, op.synced)
    elif direction == "download_only":
        if op.action == "delete_remote":
            return Op("download", op.path, op.local, op.remote, op.synced) if op.remote else Op("skip", op.path)
        if op.action == "upload":
            return Op("skip", op.path, op.local, op.remote, op.synced, detail="Download-only mapping")
        if op.action == "conflict" and op.remote and not op.local:
            return Op("download", op.path, None, op.remote, op.synced)
    return op


def conflict_copy_name(path: str, suffix: str) -> str:
    head, _, name = path.rpartition("/")
    stem, dot, ext = name.rpartition(".")
    new = f"{stem}.remote-conflict-{suffix}.{ext}" if dot and stem else f"{name}.remote-conflict-{suffix}"
    return f"{head}/{new}" if head else new
