"""Unified multi-engine (Codex + Claude Code) persistent session store with full lineage & legacy `~/.codex-seamless` import."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import EngineName
from .handoff import HandoffPacket
from .isolation import default_seam_home
from .redact import redact_text


def _utc_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_session_id(engine: EngineName) -> str:
    prefix = {"codex": "cx", "claude": "cc", "gemini": "gm"}.get(engine, "cx")
    stamp = datetime.now().strftime("%m%d_%H%M")
    return f"{prefix}_{stamp}_{secrets.token_hex(6)}"


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(8):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 7:
                path.write_text(text, encoding="utf-8")
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                return
            time.sleep(0.03 * (attempt + 1))


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def _read_session_summary(sdir: Path, *, legacy: bool = False) -> dict[str, Any] | None:
    state_p = sdir / "session.json"
    if not state_p.is_file():
        return None
    try:
        state = json.loads(state_p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(state, dict) or not isinstance(state.get("parts") or [], list):
        return None
    parts = [p for p in (state.get("parts") or []) if isinstance(p, dict)]
    latest = parts[-1] if parts else {}
    try:
        total_calls = sum(int(p.get("api_calls") or 0) for p in parts)
        total_turns = sum(int(p.get("user_turns") or 0) for p in parts)
        latest_index = int(latest.get("part_index") or len(parts))
    except (TypeError, ValueError, OverflowError):
        return None
    lock_p = sdir / "owner.lock"
    owner_pid = 0
    active_elsewhere = False
    if lock_p.is_file():
        try:
            owner_pid = int(json.loads(lock_p.read_text(encoding="utf-8")).get("pid") or 0)
            if owner_pid and owner_pid != os.getpid() and _is_pid_alive(owner_pid):
                active_elsewhere = True
        except Exception:
            pass
    return {
        "session_id": str(state.get("session_id") or sdir.name),
        "engine": str(state.get("engine") or "codex"),
        "title": str(state.get("title") or "新会话"),
        "cwd": str(state.get("cwd") or ""),
        "created_at": str(state.get("created_at") or ""),
        "updated_at": str(state.get("updated_at") or ""),
        "parts_count": len(parts),
        "total_calls": total_calls,
        "total_turns": total_turns,
        "latest_part_index": latest_index,
        "latest_thread_id": str(latest.get("thread_id") or ""),
        "latest_status": str(latest.get("status") or "idle"),
        "thread_ids": [str(p.get("thread_id") or "") for p in parts if p.get("thread_id")],
        "owner_pid": owner_pid,
        "active_elsewhere": active_elsewhere,
        "root": str(sdir),
        "legacy": legacy,
    }


def sessions_root(seam_home: Path | None = None) -> Path:
    return (seam_home or default_seam_home()) / "sessions"


def trash_root(seam_home: Path | None = None) -> Path:
    return (seam_home or default_seam_home()) / "trash"


def _purge_expired_trash(seam_home: Path | None = None, max_age_days: int = 7) -> None:
    troot = trash_root(seam_home)
    if not troot.is_dir():
        return
    cutoff = time.time() - max_age_days * 86400
    for d in list(troot.iterdir()):
        if not d.is_dir():
            continue
        try:
            if d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def _legacy_codex_seamless_dirs() -> list[Path]:
    legacy_root = Path.home() / ".codex-seamless" / "workspaces"
    if not legacy_root.is_dir():
        return []
    out: list[Path] = []
    for ws in legacy_root.iterdir():
        sroot = ws / "sessions"
        if sroot.is_dir():
            for sdir in sroot.iterdir():
                if sdir.is_dir() and (sdir / "session.json").is_file():
                    out.append(sdir)
    return out


def list_all_sessions(
    seam_home: Path | None = None,
    *,
    engine: EngineName | None = None,
    cwd: Path | None = None,
    include_legacy: bool = False,
    include_empty: bool = False,
) -> list[dict[str, Any]]:
    """List sessions across `~/.seam/sessions` (plus read-only compatibility for legacy `~/.codex-seamless`)."""
    seen: set[str] = set()
    items: list[dict[str, Any]] = []

    sroot = sessions_root(seam_home)
    if sroot.is_dir():
        for sdir in sroot.iterdir():
            if not sdir.is_dir():
                continue
            meta = _read_session_summary(sdir, legacy=False)
            if meta is None:
                continue
            seen.add(meta["session_id"])
            items.append(meta)

    if include_legacy:
        for ldir in _legacy_codex_seamless_dirs():
            meta = _read_session_summary(ldir, legacy=True)
            if meta is None or meta["session_id"] in seen:
                continue
            seen.add(meta["session_id"])
            items.append(meta)

    if engine is not None:
        items = [x for x in items if x["engine"] == engine]
    if cwd is not None:
        cwd_norm = str(cwd.resolve()).lower()
        items = [x for x in items if x["cwd"] and str(Path(x["cwd"]).resolve()).lower() == cwd_norm]
    if not include_empty:
        items = [x for x in items if x["total_calls"] > 0 or x["total_turns"] > 0 or x["parts_count"] > 1]

    items.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or "", reverse=True)
    return items


def find_session_globally(
    query: str,
    *,
    seam_home: Path | None = None,
    engine: EngineName | None = None,
    preferred_cwd: Path | None = None,
    include_legacy: bool = False,
) -> tuple[dict[str, Any] | None, int | None]:
    """Resolve session by `<id>@<part>`, session_id prefix/suffix, any historical thread_id, or title keyword."""
    q = (query or "").strip()
    if not q:
        return None, None
    req_part: int | None = None
    if "@" in q:
        base, p_str = q.rsplit("@", 1)
        if p_str.isdigit():
            q = base.strip()
            req_part = int(p_str)
    ql = q.lower()
    all_items = list_all_sessions(
        seam_home, engine=engine, include_legacy=include_legacy, include_empty=True
    )
    if preferred_cwd is not None:
        pref_str = str(preferred_cwd.resolve()).lower()
        all_items.sort(
            key=lambda x: (
                0 if x["cwd"] and str(Path(x["cwd"]).resolve()).lower() == pref_str else 1,
                -(1 if x["total_calls"] > 0 else 0),
            )
        )

    # 1. Exact session_id
    for it in all_items:
        if it["session_id"].lower() == ql:
            return it, req_part
    # 2. Prefix or 4-char suffix
    for it in all_items:
        sid = it["session_id"].lower()
        if sid.startswith(ql) or (len(ql) >= 4 and sid.endswith(ql)):
            return it, req_part
    # 3. Historical thread_id match (returns the matched part index too!)
    for it in all_items:
        for idx, tid in enumerate(it.get("thread_ids") or [], 1):
            if tid and (tid.lower() == ql or tid.lower().startswith(ql)):
                return it, (req_part or idx)
    # 4. Title keyword match
    for it in all_items:
        if ql in it["title"].lower():
            return it, req_part
    return None, None


def adopt_legacy_session(meta: dict[str, Any], seam_home: Path | None = None) -> Path:
    """Non-destructively copy a legacy `~/.codex-seamless` session into `~/.seam/sessions/<id>` when resumed."""
    dest = sessions_root(seam_home) / meta["session_id"]
    if dest.exists():
        return dest
    src = Path(meta["root"])
    shutil.copytree(src, dest)
    state_p = dest / "session.json"
    if state_p.is_file():
        st = json.loads(state_p.read_text(encoding="utf-8"))
        st.setdefault("engine", "codex")
        _atomic_write_json(state_p, st)
    return dest


def list_trashed(home: Path) -> list[dict[str, Any]]:
    root = trash_root(home)
    if not root.is_dir():
        return []
    return [meta for d in root.iterdir() if d.is_dir() and not d.is_symlink()
            and (meta := _read_session_summary(d)) and meta["session_id"] == d.name]


def move_session(home: Path, sid: str, *, restore=False, force=False):
    """Move exactly one session without replacing another session or touching its working tree."""
    if not isinstance(sid, str) or not sid or Path(sid).name != sid or sid in (".","..") or ":" in sid:
        raise ValueError("会话 ID 无效")
    source, target = sessions_root(home), trash_root(home)
    if restore:
        source, target = target, source
    src, dest = source / sid, target / sid
    if (src.is_symlink() or src.resolve() != source.resolve() / sid
            or (src / "session.json").is_symlink() or target.is_symlink()):
        raise ValueError("会话目录无效")
    meta = _read_session_summary(src)
    if not meta or meta["session_id"] != sid:
        raise ValueError("会话未找到")
    if not force and meta["active_elsewhere"]:
        raise RuntimeError("会话正在使用")
    target.mkdir(parents=True, exist_ok=True)
    if dest.exists() or dest.is_symlink():
        raise ValueError("目标已存在同名会话，未覆盖")
    if not restore:
        os.utime(src, None)  # Trash age starts at deletion, even for an old session.
    src.rename(dest)
    return dict(meta, root=str(dest))


def delete_session_globally(
    query: str,
    *,
    seam_home: Path | None = None,
    force: bool = False,
    soft: bool = False,
) -> dict[str, Any]:
    meta, _ = find_session_globally(query, seam_home=seam_home, include_legacy=False)
    if meta is None:
        raise KeyError(f"找不到 seam 会话 {query!r}（旧 ~/.codex-seamless 归档默认只读保护）。")
    if meta["active_elsewhere"] and not force:
        raise RuntimeError(f"会话 {meta['session_id']} 正在另一终端运行 (PID={meta['owner_pid']})。")
    src = Path(meta["root"])
    if soft:
        _purge_expired_trash(seam_home)
        move_session(seam_home or default_seam_home(), meta["session_id"], force=force)
    else:
        shutil.rmtree(src, ignore_errors=True)
    return meta


def restore_deleted_session(session_id: str, *, seam_home: Path | None = None) -> dict[str, Any]:
    """Restore a recently soft-deleted session from `~/.seam/trash/` back into `~/.seam/sessions/`."""
    try:
        return move_session(seam_home or default_seam_home(), session_id, restore=True)
    except ValueError as exc:
        raise KeyError(str(exc)) from None


def prune_empty_sessions(seam_home: Path | None = None) -> int:
    sroot = sessions_root(seam_home)
    if not sroot.is_dir():
        return 0
    removed = 0
    for sdir in list(sroot.iterdir()):
        if not sdir.is_dir():
            continue
        meta = _read_session_summary(sdir, legacy=False)
        if meta is None:
            continue
        if meta["active_elsewhere"]:
            continue
        if meta["total_calls"] == 0 and meta["total_turns"] == 0 and meta["parts_count"] <= 1:
            shutil.rmtree(sdir, ignore_errors=True)
            removed += 1
    return removed


class SessionStore:
    """Lazy, atomic, multi-engine session persistence for one active seam session."""

    def __init__(
        self,
        *,
        cwd: Path,
        engine: EngineName = "codex",
        seam_home: Path | None = None,
        session_id: str | None = None,
        lazy: bool = True,
    ) -> None:
        self.cwd = cwd.resolve()
        self.engine: EngineName = engine
        self.seam_home = (seam_home or default_seam_home()).resolve()
        self.session_id = session_id or _new_session_id(engine)
        self.root = sessions_root(self.seam_home) / self.session_id
        self._materialized = (self.root / "session.json").is_file()
        if not lazy:
            self._ensure_materialized()

    def _ensure_materialized(self) -> None:
        if self._materialized and (self.root / "session.json").is_file():
            return
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "handoffs").mkdir(exist_ok=True)
        (self.root / "transcripts").mkdir(exist_ok=True)
        if not (self.root / "session.json").is_file():
            now = _utc_now()
            _atomic_write_json(
                self.root / "session.json",
                {
                    "session_id": self.session_id,
                    "engine": self.engine,
                    "cwd": str(self.cwd),
                    "title": "新会话",
                    "created_at": now,
                    "updated_at": now,
                    "parts": [],
                },
            )
        self._materialized = True

    def claim_ownership(self) -> None:
        if not self._materialized:
            return
        _atomic_write_json(self.root / "owner.lock", {"pid": os.getpid(), "claimed_at": _utc_now()})

    def release_ownership(self) -> None:
        lock_p = self.root / "owner.lock"
        if lock_p.is_file():
            try:
                owner = int(json.loads(lock_p.read_text(encoding="utf-8")).get("pid") or 0)
                if owner == os.getpid():
                    lock_p.unlink(missing_ok=True)
            except Exception:
                pass

    def load_state(self) -> dict[str, Any]:
        p = self.root / "session.json"
        if not p.is_file():
            return {
                "session_id": self.session_id,
                "engine": self.engine,
                "cwd": str(self.cwd),
                "title": "新会话",
                "parts": [],
            }
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {"session_id": self.session_id, "engine": self.engine, "cwd": str(self.cwd), "parts": []}

    def set_title(self, title: str, *, only_if_default: bool = False) -> str:
        clean = " ".join((title or "").strip().split())[:64] or "新会话"
        self._ensure_materialized()
        st = self.load_state()
        if only_if_default and st.get("title") not in ("", "新会话", "未命名会话"):
            return str(st["title"])
        st["title"] = clean
        st["updated_at"] = _utc_now()
        _atomic_write_json(self.root / "session.json", st)
        return clean

    def update_metadata(self, **fields: Any) -> dict[str, Any]:
        """Persist per-session settings (model, effort, goal_enabled, pinned_goal, last_rollover_summary)."""
        self._ensure_materialized()
        st = self.load_state()
        for k, v in fields.items():
            st[k] = v
        st["updated_at"] = _utc_now()
        _atomic_write_json(self.root / "session.json", st)
        return st

    def append_scrollback_lines(self, ansi_lines: list[str], *, max_lines: int = 800) -> None:
        """Append redacted colored ANSI terminal lines so multi-Part visual history persists across restarts."""
        if not ansi_lines:
            return
        self._ensure_materialized()
        p = self.root / "scrollback.ansi"
        existing: list[str] = []
        if p.is_file():
            try:
                existing = p.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:
                existing = []
        cleaned = [redact_text(line) for line in ansi_lines if isinstance(line, str)]
        merged = (existing + cleaned)[-max_lines:]
        _atomic_write_text(p, "\n".join(merged) + "\n")

    def read_scrollback_lines(self, limit: int = 500) -> list[str]:
        p = self.root / "scrollback.ansi"
        if not p.is_file():
            return []
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            return lines[-limit:]
        except Exception:
            return []

    def record_part(self, part_record: dict[str, Any]) -> None:
        self._ensure_materialized()
        self.claim_ownership()
        st = self.load_state()
        parts: list[dict[str, Any]] = [p for p in (st.get("parts") or []) if isinstance(p, dict)]
        idx = int(part_record["part_index"])
        replaced = False
        for i, existing in enumerate(parts):
            if int(existing.get("part_index") or -1) == idx:
                parts[i] = {**existing, **part_record, "updated_at": _utc_now()}
                replaced = True
                break
        if not replaced:
            parts.append({**part_record, "created_at": _utc_now(), "updated_at": _utc_now()})
        st["parts"] = parts
        st["engine"] = self.engine
        st["updated_at"] = _utc_now()
        _atomic_write_json(self.root / "session.json", st)

    def append_timeline(self, role: str, part_index: int, content: str, meta: dict[str, Any] | None = None) -> None:
        self._ensure_materialized()
        row = {
            "ts": _utc_now(),
            "role": role,
            "part_index": part_index,
            "content": content,
            "meta": meta or {},
        }
        with (self.root / "timeline.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def read_timeline(self, limit: int = 30) -> list[dict[str, Any]]:
        p = self.root / "timeline.jsonl"
        if not p.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append(obj)
            except Exception:
                continue
        return rows

    def save_handoff(self, packet: HandoffPacket) -> Path:
        self._ensure_materialized()
        p = self.root / "handoffs" / f"part-{packet.part_index:03d}.json"
        _atomic_write_json(
            p,
            {
                "part_index": packet.part_index,
                "status": packet.status,
                "reason": packet.reason,
                "raw_xml": packet.raw_xml,
                "goal": packet.goal,
                "anchors": packet.anchors,
                "modified_files": packet.modified_files,
                "verified": packet.verified,
                "ruled_out": packet.ruled_out,
                "next_actions": packet.next_actions,
                "redacted_rules": packet.redacted_rules,
                "synthesized": packet.synthesized,
                "transcript_path": packet.transcript_path,
                "opening_line": packet.opening_line,
                "snapshot": packet.snapshot,
            },
        )
        _atomic_write_text(self.root / "handoffs" / f"part-{packet.part_index:03d}.md", packet.to_markdown())
        return p

    def load_handoff_for_part(self, part_index: int) -> HandoffPacket | None:
        p = self.root / "handoffs" / f"part-{part_index:03d}.json"
        if not p.is_file():
            return None
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            allowed = set(HandoffPacket.__dataclass_fields__.keys())
            return HandoffPacket(**{k: v for k, v in d.items() if k in allowed})
        except Exception:
            return None

    def load_latest_handoff(self) -> HandoffPacket | None:
        hdir = self.root / "handoffs"
        if not hdir.is_dir():
            return None
        files = sorted(hdir.glob("part-*.json"))
        if not files:
            return None
        try:
            d = json.loads(files[-1].read_text(encoding="utf-8"))
            allowed = set(HandoffPacket.__dataclass_fields__.keys())
            return HandoffPacket(**{k: v for k, v in d.items() if k in allowed})
        except Exception:
            return None

    def save_transcript(self, part_index: int, markdown_text: str) -> Path:
        self._ensure_materialized()
        p = self.root / "transcripts" / f"part-{part_index:03d}.md"
        _atomic_write_text(p, markdown_text)
        return p

    def write_system_prompt_file(self, part_index: int, content: str) -> Path:
        """Write invisible system/rollover instructions to disk so CLI argv limits & escaping quirks are avoided."""
        self._ensure_materialized()
        p = self.root / "handoffs" / f"part-{part_index:03d}-sys.txt"
        _atomic_write_text(p, content)
        return p

    def get_lineage(self) -> dict[str, Any]:
        st = self.load_state()
        parts_out: list[dict[str, Any]] = []
        for p in st.get("parts") or []:
            if not isinstance(p, dict):
                continue
            idx = int(p.get("part_index") or 0)
            hp = self.root / "handoffs" / f"part-{idx:03d}.md"
            tp = self.root / "transcripts" / f"part-{idx:03d}.md"
            parts_out.append(
                {
                    **p,
                    "handoff_card": str(hp) if hp.is_file() else None,
                    "transcript": str(tp) if tp.is_file() else None,
                }
            )
        return {
            "session_id": self.session_id,
            "engine": str(st.get("engine") or self.engine),
            "title": str(st.get("title") or "新会话"),
            "cwd": str(st.get("cwd") or self.cwd),
            "parts": parts_out,
        }

    def cleanup_if_empty(self) -> bool:
        if not self._materialized or not self.root.is_dir():
            return False
        meta = _read_session_summary(self.root, legacy=False)
        if meta and meta["total_calls"] == 0 and meta["total_turns"] == 0 and meta["parts_count"] <= 1:
            shutil.rmtree(self.root, ignore_errors=True)
            self._materialized = False
            return True
        return False
