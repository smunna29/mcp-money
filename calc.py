"""Calcoli di mcp-money: dai saldi di fine mese ricava entrate, spese e risparmi.

messo da parte = variazione dei conti in banca (entrate - spese, senza contanti e salvadanai)
spesa del mese = entrate arrivate (+/- giroconti tra persone) - messo da parte
(come nel foglio: Spesa Mia = Stipendio + Assegno Unico - variazione del Saldo mio)
Le valute estere (sterline, dollari) e i buoni pasto sono convertiti in euro con il cambio di ogni mese
(saldo di fine mese col cambio del mese, saldo del mese prima col cambio del mese prima), come nel foglio:
la variazione del cambio finisce quindi nel "messo da parte" e nelle spese, come in "Spesa Laura".
"""
import re

OWNERS = ("sergio", "laura", "insieme")
KINDS = ("banca", "contanti", "da_parte")
CURS = ("EUR", "GBP", "USD", "BUONI")
RATE_FIELD = {"GBP": "fx_gbp", "USD": "fx_usd", "BUONI": "fx_buoni"}
DEFAULT_RATE = {"GBP": 1.0, "USD": 1.0, "BUONI": 7.0}


_GENERIC = {"salvadanaio", "conto", "risparmi", "risparmio", "fisso", "carta"}


def _linked(acc_name: str, label: str) -> bool:
    """True se l'etichetta dell'accantonato (es. 'per Martina') riguarda questo conto (es. 'Salvadanaio Martina')."""
    toks = [t for t in re.findall(r"[a-zà-ÿ]{4,}", str(acc_name or "").lower()) if t not in _GENERIC]
    lab = str(label or "").lower()
    return bool(lab) and any(t in lab for t in toks)


def prev_month(m: str) -> str:
    y, mo = int(m[:4]), int(m[5:7])
    return f"{y - 1}-12" if mo == 1 else f"{y}-{mo - 1:02d}"


def months_of(year: int) -> list[str]:
    return [f"{year}-{i:02d}" for i in range(1, 13)]


def _num(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def rate(cur: str, month: str, fx: dict) -> float:
    """Valore in euro di 1 unità di 'cur' nel mese (se manca, l'ultimo noto prima; poi il valore predefinito)."""
    if cur not in RATE_FIELD:
        return 1.0
    table = fx.get(cur, {})
    if _num(table.get(month)) > 0:
        return _num(table[month])
    older = [k for k in table if k <= month and _num(table[k]) > 0]
    return _num(table[max(older)]) if older else DEFAULT_RATE[cur]


def _balance(snaps: dict, acc_id: str, month: str):
    """(saldo, valuta) più recente <= month, oppure None."""
    ks = [m for (a, m) in snaps if a == acc_id and m <= month]
    return snaps[(acc_id, max(ks))] if ks else None


def month_report(month, accounts, snaps, fx, movs) -> dict:
    prev = prev_month(month)
    closed = any(m == month for (_, m) in snaps)
    has_base = any(m <= prev for (_, m) in snaps)
    rates = {c: rate(c, month, fx) for c in RATE_FIELD}
    rates_prev = {c: rate(c, prev, fx) for c in RATE_FIELD}
    zero = lambda: dict(start=0.0, end=0.0, income=0.0, big=0.0, saved=0.0, giro=0.0, pending=0.0, pending_out=0.0, bank_end=0.0, reserved=0.0, savings=0.0, excluded=0.0)
    per = {o: zero() for o in OWNERS}
    kinds = {k: 0.0 for k in KINDS}
    banks = 0.0
    res_list = []
    accs = []
    for a in accounts:
        now = _balance(snaps, a["id"], month)
        if now is None:
            continue
        before = _balance(snaps, a["id"], prev)
        new_acc = before is None
        before = before or now  # conto nuovo: si assume aperto con questo saldo
        explicit = (a["id"], month) in snaps
        k_now = rates.get(now[1], 1.0)
        k_prev = k_now if new_acc else rates_prev.get(before[1], 1.0)
        o = a.get("owner") if a.get("owner") in OWNERS else "insieme"
        per[o]["start"] += before[0] * k_prev
        per[o]["end"] += now[0] * k_now
        res_eur = min(max(_num(a.get("reserved")), 0.0), max(now[0], 0.0)) * k_now
        per[o]["reserved"] += res_eur
        if res_eur > 0:
            res_list.append((a["id"], a.get("reserved_label"), res_eur))
        kd = a.get("kind") if a.get("kind") in KINDS else "banca"
        kinds[kd] += now[0] * k_now
        ib = a.get("in_banks")  # None = automatico: contano i conti in banca
        if ib is True or (ib is None and kd == "banca"):
            banks += now[0] * k_now
        delta = now[0] * k_now - before[0] * k_prev
        if kd == "banca" and a.get("in_banks") is not False:  # "Saldo Laura": conti in banca veri, senza i fissi (in_banks = False)
            per[o]["bank_end"] += now[0] * k_now
        if kd == "banca":  # "messo da parte" = variazione dei conti in banca (come nel foglio: Saldo mio / Saldo Laura)
            per[o]["saved"] += delta
        elif kd == "da_parte":  # soldi finiti nei salvadanai/risparmi
            per[o]["savings"] += delta
        accs.append({"id": a["id"], "now": now[0], "cur": now[1], "prev": before[0], "prev_cur": before[1],
                     "explicit": explicit, "eur": now[0] * k_now})
    names = {a["id"]: a.get("name") for a in accounts}
    for x in accs:  # soldi accantonati in altri conti che "appartengono" a questo (es. 3.000 € in Sella per Martina)
        x["extra"] = sum(e for rid, lab, e in res_list if rid != x["id"] and _linked(names.get(x["id"]), lab))
    for mv in movs:
        if mv.get("month") != month:
            continue
        o = mv.get("owner") if mv.get("owner") in OWNERS else "insieme"
        amt = _num(mv.get("amount"))
        if mv.get("type") == "giro":  # soldi passati da una persona all'altra: non sono spese né entrate
            t = mv.get("to_owner") if mv.get("to_owner") in OWNERS else "insieme"
            per[o]["giro"] -= amt
            per[t]["giro"] += amt
        elif mv.get("type") == "escluso":  # uscite che non sono spese (es. eredità): non entrano nel conto delle spese
            per[o]["excluded"] += amt
        elif mv.get("type") == "entrata":
            if mv.get("received") is False:  # entrata attesa, non ancora sul conto: non conta nelle spese
                per[o]["pending"] += amt
            else:
                per[o]["income"] += amt
        elif mv.get("received") is False:  # spesa prevista, non ancora uscita dal conto: abbassa il "previsto"
            per[o]["pending_out"] += amt
        else:
            per[o]["big"] += amt
    ready = closed and has_base
    tot = zero()
    for o in OWNERS:
        p = per[o]
        p["spent"] = p["income"] + p["giro"] - p["saved"] - p["excluded"] if ready else None
        p["rest"] = (p["spent"] - p["big"]) if ready else None
        for k in tot:
            tot[k] += p[k]
    tot["spent"] = tot["income"] + tot["giro"] - tot["saved"] - tot["excluded"] if ready else None
    tot["rest"] = (tot["spent"] - tot["big"]) if ready else None
    reason = "no_snapshot" if not closed else ("no_base" if not has_base else None)
    return {"month": month, "closed": closed, "ready": ready, "reason": reason, "rates": rates, "rates_prev": rates_prev,
            "per": per, "total": tot, "kinds": kinds, "banks": banks, "accounts": accs}


def build_state(year: int, accounts, snapshots, months_rows, movements, recurring) -> dict:
    snaps = {}
    acc_cur = {a["id"]: (a.get("currency") if a.get("currency") in CURS else "EUR") for a in accounts}
    for s in snapshots:
        if s.get("balance") is None:
            continue
        cur = s.get("currency") if s.get("currency") in CURS else acc_cur.get(s["account_id"], "EUR")
        snaps[(s["account_id"], s["month"])] = (_num(s["balance"]), cur)
    fx = {c: {m["id"]: _num(m.get(f)) for m in months_rows if _num(m.get(f)) > 0} for c, f in RATE_FIELD.items()}
    keys = [f"{year - 1}-12"] + months_of(year)
    reports = {m: month_report(m, accounts, snaps, fx, movements) for m in keys[1:]}
    base = month_report(keys[0], accounts, snaps, fx, [])
    year_tot = dict(income=0.0, spent=0.0, big=0.0, rest=0.0, saved=0.0)
    by_owner = {o: dict(income=0.0, spent=0.0, big=0.0, saved=0.0) for o in OWNERS}
    for r in reports.values():
        if not r["ready"]:
            continue
        for k in year_tot:
            year_tot[k] += r["total"][k]
        for o in OWNERS:
            for k in by_owner[o]:
                by_owner[o][k] += r["per"][o][k]
    last = [r for r in reports.values() if r["closed"]]
    return {
        "year": year,
        "accounts": sorted(accounts, key=lambda a: (a.get("sort") or 0, a.get("name") or "")),
        "recurring": recurring,
        "movements": [m for m in movements if str(m.get("month", "")).startswith(str(year))],
        "fx": fx,
        "months": reports,
        "base": {"month": keys[0], "closed": base["closed"], "total": base["total"]["end"], "accounts": base["accounts"]},
        "year_total": year_tot,
        "year_by_owner": by_owner,
        "current_total": last[-1]["total"]["end"] if last else (base["total"]["end"] if base["closed"] else None),
    }
