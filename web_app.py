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


def _reserved(v) -> float:
    try:
        x = float(str(v or 0).replace(",", "."))
    except ValueError:
        raise ValueError("Importo accantonato non valido.") from None
    if x < 0 or x > 1e12:
        raise ValueError("Importo accantonato non valido.")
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
           "sort": float(sort), "active": bool(b.get("active", True)), "quick": bool(b.get("quick", old.get("quick") if old else False)),
           "reserved": _reserved(b.get("reserved", old.get("reserved") if old else 0)),
           "in_banks": (bool(b["in_banks"]) if b.get("in_banks") is not None else (old.get("in_banks") if old else None)),
           "reserved_label": str(b.get("reserved_label", (old or {}).get("reserved_label") or "") or "").strip()[:40] or None}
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
    typ = b.get("type") if b.get("type") in ("entrata", "spesa", "giro", "escluso") else "spesa"
    amount = _amount(b.get("amount"))
    if amount < 0:
        raise ValueError("Inserisci l'importo senza segno meno.")
    row = {"id": str(b.get("id") or "") or uuid.uuid4().hex[:12], "month": _month(b.get("month")),
           "owner": _owner(b.get("owner")), "type": typ, "label": str(b.get("label") or "").strip()[:80] or
           {"entrata": "Entrata", "spesa": "Spesa", "giro": "Giroconto", "escluso": "Escluso dalle spese"}[typ], "amount": amount,
           "rec_id": b.get("rec_id") or None, "received": False if (typ in ("entrata", "spesa") and b.get("received") is False) else True, "to_owner": _owner(b.get("to_owner")) if typ == "giro" else None}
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
    """Segna come arrivate tutte le entrate attese del mese (le spese in attesa restano da segnare una per una)."""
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
async def api_import(request: Request):
    """Importa un file di dati (conti per nome, saldi, cambi, entrate). Si può ripetere: sovrascrive, non duplica."""
    import re
    b = await _body(request)
    accounts = await asyncio.to_thread(db.load_table, "accounts")
    by_name = {str(a.get("name", "")).strip().lower(): a for a in accounts}
    order = max([a.get("sort") or 0 for a in accounts] + [0])
    new_rows, ids, upd = [], {}, []
    for a in b.get("accounts") or []:
        name = str(a.get("name") or "").strip()
        if not name:
            continue
        ex = by_name.get(name.lower())
        if ex:
            ids[name.lower()] = ex["id"]
            if "reserved" in a or a.get("quick") or "in_banks" in a or a.get("kind") in KINDS:  # aggiorna tipo, quota accantonata e conto rapido dei conti già presenti
                if a.get("kind") in KINDS:
                    ex["kind"] = a["kind"]
                if "reserved" in a:
                    ex["reserved"] = _reserved(a.get("reserved"))
                    ex["reserved_label"] = str(a.get("reserved_label") or "").strip()[:40] or None
                ex["quick"] = bool(ex.get("quick")) or bool(a.get("quick"))
                if a.get("in_banks") is not None:
                    ex["in_banks"] = bool(a["in_banks"])
                ex.setdefault("in_banks", None)
                ex.setdefault("reserved", 0)
                ex.setdefault("reserved_label", None)
                upd.append(ex)
            continue
        order += 1
        row = {"id": uuid.uuid4().hex[:12], "name": name[:60], "owner": _owner(a.get("owner")),
               "kind": a.get("kind") if a.get("kind") in KINDS else "banca",
               "currency": a.get("currency") if a.get("currency") in CURRENCIES else "EUR",
               "sort": float(order), "active": True, "quick": bool(a.get("quick")),
               "reserved": _reserved(a.get("reserved")), "reserved_label": str(a.get("reserved_label") or "").strip()[:40] or None,
               "in_banks": (bool(a["in_banks"]) if a.get("in_banks") is not None else None)}
        new_rows.append(row)
        ids[name.lower()] = row["id"]
    await asyncio.to_thread(db.upsert_rows, "accounts", new_rows)
    await asyncio.to_thread(db.upsert_rows, "accounts", upd)
    snaps, skipped = [], 0
    for s in b.get("snapshots") or []:
        aid = ids.get(str(s.get("account") or "").strip().lower())
        if not aid:
            skipped += 1
            continue
        month = _month(s.get("month"))
        cur = s.get("currency") if s.get("currency") in CURRENCIES else "EUR"
        snaps.append({"id": f"{month}_{aid}", "month": month, "account_id": aid, "balance": _amount(s.get("balance")), "currency": cur})
    await asyncio.to_thread(db.upsert_rows, "snapshots", snaps)
    old_months = {m["id"]: m for m in await asyncio.to_thread(db.load_table, "months")}
    mrows = []
    for m in b.get("months") or []:
        mid = _month(m.get("id"))
        o = old_months.get(mid, {})
        mrows.append({"id": mid, "fx_gbp": m.get("fx_gbp", o.get("fx_gbp")), "fx_usd": m.get("fx_usd", o.get("fx_usd")),
                      "fx_buoni": m.get("fx_buoni", o.get("fx_buoni"))})
    await asyncio.to_thread(db.upsert_rows, "months", mrows)
    movs = []
    for m in b.get("movements") or []:
        typ = m.get("type") if m.get("type") in ("entrata", "spesa", "escluso") else "entrata"
        slug = re.sub(r"[^a-z0-9]+", "", str(m.get("label") or "").lower())[:20]
        movs.append({"id": f"imp_{_month(m.get('month'))}_{typ}_{_owner(m.get('owner'))}_{slug}", "month": _month(m.get("month")),
                     "owner": _owner(m.get("owner")), "type": typ, "label": str(m.get("label") or "")[:80],
                     "amount": _amount(m.get("amount")), "rec_id": None, "received": m.get("received") is not False, "to_owner": None})
    await asyncio.to_thread(db.upsert_rows, "movements", movs)
    for mid in b.get("remove_movements") or []:
        await asyncio.to_thread(db.delete_by_id, "movements", str(mid))
    removed = 0
    used = {s.get("account_id") for s in await asyncio.to_thread(db.load_table, "snapshots")}
    for name in b.get("remove_if_empty") or []:
        a = by_name.get(str(name).strip().lower())
        if a and a["id"] not in used:
            await asyncio.to_thread(db.delete_by_id, "accounts", a["id"])
            removed += 1
    return JSONResponse({"ok": True, "accounts_created": len(new_rows), "snapshots": len(snaps), "movements": len(movs),
                         "months": len(mrows), "removed": removed, "skipped": skipped}, headers=NO_STORE)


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
    Route("/api/import", api_import, methods=["POST"]),
    Route("/api/export", api_export, methods=["GET"]),
    Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
]

if not APP_PIN:
    print("ATTENZIONE: APP_PIN non impostato: i dati finanziari sono aperti a chiunque conosca l'indirizzo.")

app = Starlette(routes=routes)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
