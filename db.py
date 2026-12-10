"""Livello dati di mcp-money: Supabase (REST) se configurato, altrimenti file JSON locali in data/."""
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
_LOCK = threading.RLock()


def _data_dir() -> Path:
    return Path(os.getenv("DATA_DIR") or (BASE_DIR / "data"))


def _sb_config() -> Optional[tuple[str, str]]:
    url = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY") or "").strip()
    return (url, key) if url and key else None


def has_supabase() -> bool:
    return _sb_config() is not None


def _sb_request(method: str, path: str, payload=None, prefer: Optional[str] = None):
    cfg = _sb_config()
    if not cfg:
        raise RuntimeError("Supabase non configurato (SUPABASE_URL / SUPABASE_KEY).")
    url, key = cfg
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"apikey": key, "Content-Type": "application/json", "Prefer": prefer or "return=representation"}
    if key.startswith("eyJ"):  # chiavi JWT classiche; le nuove sb_secret_... vanno solo in 'apikey'
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(f"{url}/rest/v1/{path.lstrip('/')}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else []
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Errore Supabase ({exc.code}) su {path.split('?')[0]}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Supabase non raggiungibile: {exc.reason}") from exc


def _file(table: str) -> Path:
    return _data_dir() / f"{table}.json"


def _read_local(table: str) -> list[dict]:
    path = _file(table)
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def _write_local(table: str, rows: list[dict]) -> None:
    path = _file(table)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def load_table(table: str) -> list[dict]:
    if has_supabase():
        rows = _sb_request("GET", f"{table}?select=*&limit=10000")
        return rows if isinstance(rows, list) else []
    with _LOCK:
        return _read_local(table)


def upsert_rows(table: str, rows: list[dict]) -> None:
    """Inserisce o aggiorna (per id). Le righe devono avere tutte le stesse chiavi."""
    if not rows:
        return
    if has_supabase():
        _sb_request("POST", f"{table}?on_conflict=id", rows, prefer="resolution=merge-duplicates,return=minimal")
        return
    with _LOCK:
        current = _read_local(table)
        index = {str(r.get("id")): i for i, r in enumerate(current)}
        for row in rows:
            key = str(row.get("id"))
            if key in index:
                current[index[key]] = dict(row)
            else:
                index[key] = len(current)
                current.append(dict(row))
        _write_local(table, current)


def delete_by_id(table: str, row_id) -> None:
    if has_supabase():
        _sb_request("DELETE", f"{table}?id=eq.{urllib.parse.quote(str(row_id), safe='')}", prefer="return=minimal")
        return
    with _LOCK:
        _write_local(table, [r for r in _read_local(table) if str(r.get("id")) != str(row_id)])
