"""Per-user Windows data protection. Never fall back to plaintext on DPAPI errors."""
import base64
import ctypes
import os
import json

from .isolation import atomic_write_text


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def transform(data, decrypt):
    buf = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buf))
    dest = Blob()
    api = ctypes.windll.crypt32
    call = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not call(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(dest)):
        raise ValueError("Windows 凭据保护失败，请使用保存配置时的系统账号")
    try:
        return ctypes.string_at(dest.data, dest.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dest.data))


def seal(value):
    if not value or os.name != "nt" or isinstance(value, dict):
        return value
    return {"dpapi": base64.b64encode(transform(value.encode(), False)).decode()}


def reveal(value):
    if isinstance(value, dict):
        if os.name != "nt" or "dpapi" not in value:
            raise ValueError("此配置需要原 Windows 用户解锁")
        return transform(base64.b64decode(value["dpapi"], validate=True), True).decode()
    return value


def write_config(path, raw):
    data = {k: seal(v) if k.endswith("api_key") else v for k, v in raw.items()}
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
    if os.name != "nt":
        path.chmod(0o600)


def migrate(home):
    from .isolation import _file_lock, secrets_path
    path = secrets_path(home)
    if os.name == "nt" and path.exists():
        with _file_lock(home / "secrets.lock"):
            raw = json.loads(path.read_text(encoding="utf8"))
            if isinstance(raw, dict) and any(k.endswith("api_key") and isinstance(v, str) and v for k,v in raw.items()):
                write_config(path, raw)
