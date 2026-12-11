"""Conti AI: API REST + PWA per tenere traccia di entrate, spese e risparmi partendo dai saldi di fine mese."""
import asyncio
import json
import os
import uuid
from pathlib import Path
from typing import Optional

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

import calc
import db

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
APP_PIN = (os.getenv("APP_PIN") or "").strip()
NO_STORE = {"Cache-Control": "no-store"}
KINDS = calc.KINDS
CURRENCIES = calc.CURS


def _pin_error(request: Request) -> Optional[JSONResponse]:
    if APP_PIN and request.headers.get("X-App-Pin", "").strip() != APP_PIN:
        return JSONResponse({"error": "PIN non valido"}, status_code=401)
    return None


def _guarded(handler):
    async def wrapper(request: Request):
        bad = _pin_error(request)
        if bad:
            return bad
        try:
            return await handler(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"error": str(exc)}, status_code=500)

    wrapper.__name__ = handler.__name__
    return wrapper


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
        return b if isinstance(b, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _month(v) -> str:
    v = str(v or "")
    if len(v) != 7 or v[4] != "-" or not v[:4].isdigit() or not v[5:].isdigit() or not 1 <= int(v[5:]) <= 12:
        raise ValueError("Mese non valido (atteso AAAA-MM).")
    return v


def _amount(v) -> float:
    try:
        x = float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        raise ValueError("Importo non valido.") from None
    if x != x or abs(x) > 1e12:
        raise ValueError("Importo non valido.")
    return round(x, 2)


def _owner(v) -> str:
    v = str(v or "").lower()
    if v not in calc.OWNERS:
        raise ValueError("Persona non valida.")
    return v


def _load_all():
    return (db.load_table("accounts"), db.load_table("snapshots"), db.load_table("months"),
            db.load_table("movements"), db.load_table("recurring"))


def _state(year: int) -> dict:
    return calc.build_state(year, *_load_all())


async def health(request: Request):
    return JSONResponse({"status": "ok"})


async def api_status(request: Request):
    return JSONResponse({"pin_required": bool(APP_PIN), "storage": "supabase" if db.has_supabase() else "file"})


@_guarded
async def api_state(request: Request):
    try:
        year = int(request.query_params.get("year") or 0)
    except ValueError:
        year = 0
    if not 2000 <= year <= 2100:
        from datetime import date
        year = date.today().year
    return JSONResponse(await asyncio.to_thread(_state, year), headers=NO_STORE)


@_guarded
async def api_account_save(request: Request):
    b = await _body(request)
    name = str(b.get("name") or "").strip()[:60]
    if not name:
        raise ValueError("Dai un nome al conto.")
    kind = b.get("kind") if b.get("kind") in KINDS else "banca"
    cur = b.get("currency") if b.get("currency") in CURRENCIES else "EUR"
    accounts = await asyncio.to_thread(db.load_table, "accounts")
    aid = str(b.get("id") or "") or uuid.uuid4().hex[:12]
    old = next((a for a in accounts if a["id"] == aid), None)
    sort = b.get("sort")
    if sort is None:
        sort = old.get("sort") if old else (max([a.get("sort") or 0 for a in accounts] + [0]) + 1)
    row = {"id": aid, "name": name, "owner": _owner(b.get("owner")), "kind": kind, "currency": cur,
           "sort": float(sort), "active": bool(b.get("active", True)), "quick": bool(b.get("quick", old.get("quick") if old else False))}
    await asyncio.to_thread(db.upsert_rows, "accounts", [row])
    return JSONResponse({"ok": True, "id": aid}, headers=NO_STORE)


@_guarded
async def api_account_delete(request: Request):
    b = await _body(request)
    aid = str(b.get("id") or "")
    snaps = await asyncio.to_thread(db.load_table, "snapshots")
    used = [s for s in snaps if s.get("account_id") == aid]
    if used:  # ha uno storico: si archivia invece di cancellare (i calcoli passati restano corretti)
        accounts = await asyncio.to_thread(db.load_table, "accounts")
        a = next((x for x in accounts if x["id"] == aid), None)
        if a:
            a["active"] = False
            await asyncio.to_thread(db.upsert_rows, "accounts", [a])
        return JSONResponse({"ok": True, "archived": True}, headers=NO_STORE)
    await asyncio.to_thread(db.delete_by_id, "accounts", aid)
    return JSONResponse({"ok": True, "archived": False}, headers=NO_STORE)


@_guarded
async def api_snapshot(request: Request):
    """Salva i saldi di fine mese: {month, balances:{account_id: numero|null}, fx_gbp?}"""
    b = await _body(request)
    month = _month(b.get("month"))
    accounts = await asyncio.to_thread(db.load_table, "accounts")
    acc_cur = {a["id"]: a.get("currency") or "EUR" for a in accounts}
    curs = b.get("currencies") or {}
    rows, to_delete = [], []
    for aid, val in (b.get("balances") or {}).items():
        sid = f"{month}_{aid}"
        if val is None or str(val).strip() == "":
            to_delete.append(sid)
        else:
            cur = curs.get(aid) if curs.get(aid) in CURRENCIES else acc_cur.get(aid, "EUR")
            rows.append({"id": sid, "month": month, "account_id": str(aid), "balance": _amount(val), "currency": cur})
    rate_in = {f: b[f] for f in ("fx_gbp", "fx_usd", "fx_buoni") if f in b}
    if rate_in:
        old = next((m for m in await asyncio.to_thread(db.load_table, "months") if m["id"] == month), {})
        row = {"id": month, "fx_gbp": old.get("fx_gbp"), "fx_usd": old.get("fx_usd"), "fx_buoni": old.get("fx_buoni")}
        for f, v in rate_in.items():
            if v is None or str(v).strip() == "":
                row[f] = None
            else:
                x = float(str(v).replace(",", "."))
                if not 0 < x < 1000:
                    raise ValueError("Cambio non valido.")
                row[f] = x
        await asyncio.to_thread(db.upsert_rows, "months", [row])
    await asyncio.to_thread(db.upsert_rows, "snapshots", rows)
    for sid in to_delete:
        await asyncio.to_thread(db.delete_by_id, "snapshots", sid)
    return JSONResponse({"ok": True}, headers=NO_STORE)


@_guarded
async def api_movement_save(request: Request):
    b = await _body(request)
    typ = b.get("type") if b.get("type") in ("entrata", "spesa", "giro") else "spesa"
    amount = _amount(b.get("amount"))
    if amount < 0:
        raise ValueError("Inserisci l'importo senza segno meno.")
    row = {"id": str(b.get("id") or "") or uuid.uuid4().hex[:12], "month": _month(b.get("month")),
           "owner": _owner(b.get("owner")), "type": typ, "label": str(b.get("label") or "").strip()[:80] or
           {"entrata": "Entrata", "spesa": "Spesa", "giro": "Giroconto"}[typ], "amount": amount,
           "rec_id": b.get("rec_id") or None, "received": False if (typ == "entrata" and b.get("received") is False) else True, "to_owner": _owner(b.get("to_owner")) if typ == "giro" else None}
    if typ == "giro" and row["to_owner"] == row["owner"]:
        raise ValueError("Il giroconto deve andare tra due persone diverse.")
    await asyncio.to_thread(db.upsert_rows, "movements", [row])
    return JSONResponse({"ok": True, "id": row["id"]}, headers=NO_STORE)


@_guarded
async def api_movement_delete(request: Request):
    b = await _body(request)
    await asyncio.to_thread(db.delete_by_id, "movements", str(b.get("id") or ""))
    return JSONResponse({"ok": True}, headers=NO_STORE)


@_guarded
async def api_recurring_save(request: Request):
    b = await _body(request)
    label = str(b.get("label") or "").strip()[:80]
    if not label:
        raise ValueError("Dai un nome all'entrata ricorrente.")
    row = {"id": str(b.get("id") or "") or uuid.uuid4().hex[:12], "owner": _owner(b.get("owner")),
           "label": label, "amount": _amount(b.get("amount")), "active": bool(b.get("active", True))}
    await asyncio.to_thread(db.upsert_rows, "recurring", [row])
    return JSONResponse({"ok": True}, headers=NO_STORE)


@_guarded
async def api_recurring_delete(request: Request):
    b = await _body(request)
    await asyncio.to_thread(db.delete_by_id, "recurring", str(b.get("id") or ""))
    return JSONResponse({"ok": True}, headers=NO_STORE)


@_guarded
async def api_apply_recurring(request: Request):
    """Aggiunge al mese le entrate ricorrenti non ancora presenti (gli importi si correggono poi a mano)."""
    b = await _body(request)
    month = _month(b.get("month"))
    rec, movs = await asyncio.gather(asyncio.to_thread(db.load_table, "recurring"),
                                     asyncio.to_thread(db.load_table, "movements"))
    have = {m.get("rec_id") for m in movs if m.get("month") == month and m.get("rec_id")}
    from datetime import datetime
    from zoneinfo import ZoneInfo
    this_month = datetime.now(ZoneInfo("Europe/Rome")).strftime("%Y-%m")
    past = month < this_month  # mesi passati: già incassate; mese in corso/futuro: "in arrivo"
    rows = [{"id": uuid.uuid4().hex[:12], "month": month, "owner": r["owner"], "type": "entrata",
             "label": r["label"], "amount": r["amount"], "rec_id": r["id"], "received": past, "to_owner": None}
            for r in rec if r.get("active", True) and r["id"] not in have]
    await asyncio.to_thread(db.upsert_rows, "movements", rows)
    return JSONResponse({"ok": True, "added": len(rows)}, headers=NO_STORE)


@_guarded
async def api_receive_all(request: Request):
    """Segna come arrivate tutte le entrate attese del mese."""
    b = await _body(request)
    month = _month(b.get("month"))
    movs = await asyncio.to_thread(db.load_table, "movements")
    rows = []
    for m in movs:
        if m.get("month") == month and m.get("type") == "entrata" and m.get("received") is False:
            m["received"] = True
            m.setdefault("to_owner", None)
            rows.append(m)
    await asyncio.to_thread(db.upsert_rows, "movements", rows)
    return JSONResponse({"ok": True, "updated": len(rows)}, headers=NO_STORE)


@_guarded
async def api_export(request: Request):
    data = await asyncio.to_thread(lambda: dict(zip(("accounts", "snapshots", "months", "movements", "recurring"), _load_all())))
    return JSONResponse(data, headers={**NO_STORE, "Content-Disposition": "attachment; filename=conti-ai-backup.json"})


async def homepage(request: Request):
    return FileResponse(STATIC_DIR / "index.html", headers=NO_STORE)


async def manifest(request: Request):
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


async def service_worker(request: Request):
    return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript", headers=NO_STORE)


routes = [
    Route("/", homepage), Route("/manifest.json", manifest), Route("/sw.js", service_worker),
    Route("/health", health),
    Route("/api/status", api_status, methods=["GET"]),
    Route("/api/state", api_state, methods=["GET"]),
    Route("/api/accounts/save", api_account_save, methods=["POST"]),
    Route("/api/accounts/delete", api_account_delete, methods=["POST"]),
    Route("/api/snapshot", api_snapshot, methods=["POST"]),
    Route("/api/movements/save", api_movement_save, methods=["POST"]),
    Route("/api/movements/delete", api_movement_delete, methods=["POST"]),
    Route("/api/recurring/save", api_recurring_save, methods=["POST"]),
    Route("/api/recurring/delete", api_recurring_delete, methods=["POST"]),
    Route("/api/recurring/apply", api_apply_recurring, methods=["POST"]),
    Route("/api/movements/receive-all", api_receive_all, methods=["POST"]),
    Route("/api/export", api_export, methods=["GET"]),
    Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
]

if not APP_PIN:
    print("ATTENZIONE: APP_PIN non impostato: i dati finanziari sono aperti a chiunque conosca l'indirizzo.")

app = Starlette(routes=routes)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
