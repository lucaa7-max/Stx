#!/usr/bin/env python3
"""Aggiorna i dati del sito: scarica da ESPN le partite nuove e scrive
   store.json  (archivio completo: sta nella cache di GitHub Actions, mai nel repository)
   data.enc    (versione compatta CIFRATA con la tua password: è l'unico file dati pubblicato)
Lo lancia GitHub Actions 4 volte al giorno. Nessuna chiave API, nessun costo.
La password arriva dal segreto MATCHLAB_PASSWORD; senza, il programma si ferma.
Non fallisce mai in silenzio: gli errori finiscono nei dati e la pagina li mostra.
"""
import base64
import datetime as dt
import hashlib
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import requests

BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"
COMPETITIONS = {
    "Champions League": "uefa.champions",
    "Europa League": "uefa.europa",
    "Conference League": "uefa.europa.conf",
    "Serie A": "ita.1",
    "Premier League": "eng.1",
    "La Liga": "esp.1",
    "Bundesliga": "ger.1",
    "Ligue 1": "fra.1",
}
CUPS = {"Champions League", "Europa League", "Conference League"}
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.getenv("MATCHLAB_DATA") or os.path.join(HERE, "data")
STORE, OUT, ENC = (os.path.join(DATA, n) for n in ("store.json", "data.json", "data.enc"))
PLAIN = os.getenv("MATCHLAB_PLAIN") == "1"      # solo per prove in locale: scrive i dati in chiaro
PASSWORD = os.getenv("MATCHLAB_PASSWORD", "")
KDF_ITER = 600_000
TZ = ZoneInfo("Europe/Rome")
EPOCH = dt.date(2020, 1, 1)
SCHEMA = 2  # 2 = con parate e gol
MAX_SECONDS = int(os.getenv("MATCHLAB_MAX_SECONDS", str(100 * 60)))  # tempo massimo per un giro
# colonna -> nomi accettati (campo "name" / "label" / "abbreviation" di ESPN, in minuscolo)
STATS = {
    "S": ("totalshots", "shots"),
    "ST": ("shotsontarget", "shots on target", "shotsongoal", "shots on goal"),
    "F": ("foulscommitted", "fouls", "fouls committed"),
    "C": ("woncorners", "corner kicks", "corners", "cornerkicks"),
    "Y": ("yellowcards", "yellow cards"),
    "O": ("offsides",),
    "P": ("saves", "goalkeepersaves", "goalkeeper saves"),
}
# "G" (gol) non viene dal box score ma dal risultato della partita
ORDER = ["S", "ST", "F", "C", "Y", "O", "P", "G"]  # stesso ordine usato da index.html (MKT)
_S = requests.Session()
_S.headers["User-Agent"] = "Mozilla/5.0 (compatible; personal-stats)"


def current_season(today=None):
    today = today or dt.date.today()
    return today.year if today.month >= 7 else today.year - 1


class Rejected(RuntimeError):
    """ESPN ha rifiutato la richiesta (errore 4xx): ripeterla uguale non serve."""


class Blocked(RuntimeError):
    """ESPN (o la sua protezione) blocca le richieste: 403 o 429 ripetuti."""


# attese (secondi) dopo un blocco temporaneo; la pausa vale per tutti i thread insieme
_WAITS = (8, 25, 70)
_PAUSE = {"until": 0.0, "blocked": False}


def _get(path, **params):
    if _PAUSE["blocked"]:
        raise Blocked("ESPN blocca le richieste (403): si riprova al prossimo aggiornamento")
    err = None
    for i in range(len(_WAITS) + 1):
        w = _PAUSE["until"] - time.time()
        if w > 0:
            time.sleep(w)
        try:
            r = _S.get(f"{BASE}/{path}", params=params, timeout=25)
            q = "&".join(f"{k}={v}" for k, v in params.items())
            if r.status_code in (403, 429):   # "Access Denied": di solito temporaneo, si aspetta e si riprova
                err = Blocked(f"HTTP {r.status_code} {path.split('/')[-1]}?{q}")
                if i < len(_WAITS):
                    _PAUSE["until"] = max(_PAUSE["until"], time.time() + _WAITS[i])
                continue
            if r.status_code in (500, 502, 503, 504):
                err = RuntimeError(f"ESPN HTTP {r.status_code}")
            elif 400 <= r.status_code < 500:
                raise Rejected(f"HTTP {r.status_code} {path.split('/')[-1]}?{q} {str(r.text)[:50]!r}")
            else:
                r.raise_for_status()
                return r.json()
        except Rejected:
            raise
        except requests.RequestException as e:
            err = e
        time.sleep(2 * (i + 1))
    if isinstance(err, Blocked):
        _PAUSE["blocked"] = True   # blocco che dura: si smette di insistere e si riprova al prossimo giro
    raise err


def _goals(v):
    if isinstance(v, dict):
        v = v.get("value", v.get("displayValue"))
    try:
        return int(float(str(v)))
    except (TypeError, ValueError):
        return None


# ESPN non documenta lo scoreboard: si prova prima un intervallo di date con limite alto,
# poi con limite basso, infine un giorno alla volta (il formato più semplice e più sicuro).
# Quando ESPN risponde con un errore 4xx si passa al formato dopo e si ricorda la scelta.
_LIMITS = (1000, 100)
_MODE = {"i": 0}


def _by_day(slug, d1, d2):
    days = [d1 + dt.timedelta(days=k) for k in range((d2 - d1).days + 1)]
    def one(d):
        time.sleep(0.1)
        return _get(f"{slug}/scoreboard", dates=f"{d:%Y%m%d}")
    with ThreadPoolExecutor(max_workers=3) as ex:   # piano: raffiche di richieste fanno scattare il blocco di ESPN
        res = list(ex.map(one, days))
    return [e for j in res for e in j.get("events", [])]


def _raw_events(slug, d1, d2):
    while _MODE["i"] < len(_LIMITS):
        lim = _LIMITS[_MODE["i"]]
        try:
            ev = _get(f"{slug}/scoreboard", dates=f"{d1:%Y%m%d}-{d2:%Y%m%d}", limit=lim).get("events", [])
        except Rejected:
            _MODE["i"] += 1
            continue
        # risposta piena fino al limite: forse troncata, meglio rifare giorno per giorno
        return ev if len(ev) < lim or d1 == d2 else _by_day(slug, d1, d2)
    return _by_day(slug, d1, d2)


def mode_text():
    return f"intervallo di date, limite {_LIMITS[_MODE['i']]}" if _MODE["i"] < len(_LIMITS) else "un giorno alla volta"


def events(slug, d1, d2):
    out, ids = [], set()
    for e in _raw_events(slug, d1, d2):
        if str(e.get("id")) in ids:
            continue
        ids.add(str(e.get("id")))
        try:
            c = e["competitions"][0]
            h = next(x for x in c["competitors"] if x["homeAway"] == "home")
            a = next(x for x in c["competitors"] if x["homeAway"] == "away")
            t = c["status"]["type"]
            out.append(dict(id=str(e["id"]), date=e["date"], home=h["team"]["displayName"],
                            away=a["team"]["displayName"], state=t.get("state"),
                            completed=bool(t.get("completed")), name=str(t.get("name", "")).upper(),
                            hg=_goals(h.get("score")), ag=_goals(a.get("score"))))
        except (KeyError, StopIteration, IndexError, TypeError):
            continue
    return out


def parse_box(j):
    """Box score -> ({'home': {col: val}, 'away': {...}}, arbitro, nomi delle statistiche viste)."""
    sides = {}
    try:
        for c in j["header"]["competitions"][0]["competitors"]:
            sides[str(c.get("id") or c.get("team", {}).get("id"))] = c.get("homeAway")
    except (KeyError, IndexError, TypeError):
        pass
    out, seen = {"home": {}, "away": {}}, set()
    for t in (j.get("boxscore") or {}).get("teams", []):
        side = t.get("homeAway") or sides.get(str(t.get("team", {}).get("id")))
        if side not in out:
            continue
        stats = t.get("statistics", [])
        for s in stats:
            seen.add(str(s.get("name")))

        def num(s):
            try:
                return float(str(s.get("displayValue", s.get("value"))).replace("%", ""))
            except ValueError:
                return None
        for by_name in (True, False):  # prima il nome tecnico, poi (solo se manca) l'etichetta
            for s in stats:
                keys = {str(s.get("name", "")).lower()} if by_name else \
                    {str(s.get(k, "")).lower() for k in ("label", "abbreviation")}
                for col, names in STATS.items():
                    if col in out[side] or not (keys & set(names)):
                        continue
                    v = num(s)
                    if v is not None:
                        out[side][col] = v
    ref = None
    for o in (j.get("gameInfo") or {}).get("officials") or []:
        ref = ref or o.get("fullName") or o.get("displayName")
    return out, ref, seen


def encrypt_text(text, password):
    """AES-256-GCM con chiave da PBKDF2-SHA256: lo stesso formato che index.html decifra nel browser."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, iv = os.urandom(16), os.urandom(12)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, KDF_ITER, 32)
    ct = AESGCM(key).encrypt(iv, text.encode("utf-8"), None)
    b = lambda x: base64.b64encode(x).decode()
    return json.dumps({"v": 1, "it": KDF_ITER, "salt": b(salt), "iv": b(iv), "ct": b(ct)}, separators=(",", ":"))


def rome_day(iso):
    t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ)
    return (t.date() - EPOCH).days, t.strftime("%H:%M")


# ---------------- archivio ----------------
def load_store():
    try:
        with open(STORE, encoding="utf-8") as f:
            s = json.load(f)
    except (FileNotFoundError, ValueError):
        s = {}
    s.setdefault("matches", {})
    s.setdefault("closed", [])
    s.setdefault("last_ok", None)
    s.setdefault("listed", {})   # stagione -> ultimo giorno già elencato (si riparte da lì, non da luglio)
    if s.get("schema") != SCHEMA:
        # archivio della versione precedente (senza parate e gol): le partite restano visibili,
        # ma vengono riscaricate in più giri per aggiungere i dati mancanti
        if s["matches"]:
            s["closed"] = []
            for r in s["matches"].values():
                if "hg" not in r and r["got"] == 1:
                    r["redo"] = 1
        s["schema"] = SCHEMA
    return s


def _lines(obj_items):
    return ",\n".join(json.dumps(k) + ":" + json.dumps(v, ensure_ascii=False, separators=(",", ":"))
                      for k, v in obj_items)


def save_store(s):
    os.makedirs(DATA, exist_ok=True)
    tmp = STORE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write('{"schema":' + str(SCHEMA) + ',"closed":' + json.dumps(sorted(s["closed"])) + ',"last_ok":' + json.dumps(s.get("last_ok"))
                + ',"listed":' + json.dumps(s.get("listed", {}), sort_keys=True) + ',"matches":{\n')
        f.write(_lines(sorted(s["matches"].items())))
        f.write("\n}}\n")
    os.replace(tmp, STORE)


def sync_season(store, slug, year, deadline, log, max_days=None):
    """Aggiunge all'archivio le partite finite non ancora presenti e ne scarica le statistiche.
    max_days: tetto di giorni da elencare in questo giro (storico facoltativo: si completa nei giri dopo)."""
    today = dt.date.today()
    tag = f"{slug}:{year}"
    closed = dt.date(year + 1, 7, 15) < today
    if closed and tag in store["closed"]:
        return 0, [], set()
    # 1) elenco partite, un mese alla volta: ogni mese finito bene viene salvato subito,
    #    così se ESPN blocca a metà il giro dopo riparte da lì invece che da luglio
    d, end = dt.date(year, 7, 1), min(dt.date(year + 1, 6, 30), today)
    last = (store.get("listed") or {}).get(tag)
    if last:   # già elencata fino a quel giorno: si riparte 10 giorni prima (per le partite finite dopo)
        d = max(d, dt.date.fromisoformat(last) - dt.timedelta(days=10))
    errors, partial, done_days = [], False, 0

    def ingest(found):
        for e in found:
            if e["state"] != "post" or not e["completed"]:
                continue
            if any(w in e["name"] for w in ("POSTPONED", "CANCEL", "ABANDON", "SUSPENDED")):
                continue
            k = f"{slug}:{e['id']}"
            old = store["matches"].get(k)
            if old is not None and "hg" not in old:
                old["hg"], old["ag"] = e["hg"], e["ag"]
            if k not in store["matches"]:
                et = "AET" in e["name"] or e["name"].endswith("PEN") or "EXTRA" in e["name"] or "SHOOTOUT" in e["name"]
                store["matches"][k] = dict(id=e["id"], slug=slug, season=year, date=e["date"], home=e["home"],
                                           away=e["away"], got=0, et=et, h={}, a={}, ref=None, hg=e["hg"], ag=e["ag"])
    while d <= end:
        if time.time() > deadline:
            errors.append("tempo massimo del giro raggiunto: si riprende al prossimo aggiornamento")
            partial = True
            break
        if max_days is not None and done_days >= max_days:
            partial = True   # non è un errore: il resto dello storico arriva nei giri successivi
            break
        d2 = min((d.replace(day=1) + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1), end)
        try:
            found = events(slug, d, d2)
        except Exception as e:
            errors.append(f"elenco partite fermo al {d:%d/%m/%Y}: {str(e)[:100]}")
            partial = True
            break
        ingest(found)
        store.setdefault("listed", {})[tag] = d2.isoformat()
        done_days += (d2 - d).days + 1
        d = d2 + dt.timedelta(days=1)
    # 2) statistiche: mai scaricate, oppure senza dati ma molto recenti (a volte arrivano dopo)
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=4)).strftime("%Y-%m-%dT%H:%MZ")
    todo = [k for k, r in store["matches"].items()
            if r["slug"] == slug and r["season"] == year and (r["got"] == 0 or r.get("redo") or (r["got"] == 2 and r["date"] >= cutoff))]
    new, seen_all = 0, set()

    def work(k):
        time.sleep(0.15)
        return k, parse_box(_get(f"{slug}/summary", event=store["matches"][k]["id"]))
    for i in range(0, len(todo), 300):
        if time.time() > deadline:
            errors.append("tempo massimo del giro raggiunto: si riprende al prossimo aggiornamento")
            break
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = [(k, ex.submit(work, k)) for k in todo[i:i + 300]]
            for k, f in futs:
                try:
                    _, (got, ref, seen) = f.result()
                except Exception as e:
                    if len(errors) < 2:
                        errors.append(str(e)[:120])
                    continue
                seen_all |= seen
                r = store["matches"][k]
                ok = len(got["home"]) >= 3 and len(got["away"]) >= 3
                if ok or not r.get("redo"):   # se un riscaricamento fallisce si tengono i dati vecchi
                    r.update(got=1 if ok else 2, h=got["home"], a=got["away"], ref=ref)
                    r.pop("redo", None)
                new += ok
        save_store(store)
        log(f"  {slug} {year}: {min(i + 300, len(todo))}/{len(todo)}")
    pending = sum(1 for r in store["matches"].values() if r["slug"] == slug and r["season"] == year and (r["got"] == 0 or r.get("redo")))
    if closed and pending == 0 and not errors and not partial and tag not in store["closed"]:
        store["closed"].append(tag)
    return new, errors, seen_all


# ---------------- esportazione per la pagina ----------------
def _n(x):
    if x is None:
        return None
    return int(x) if float(x) == int(x) else round(float(x), 2)


def fixtures(slug, days=10):
    today = dt.date.today()
    rows = []
    for e in events(slug, today, today + dt.timedelta(days=days)):
        if e["state"] == "pre":
            day, hhmm = rome_day(e["date"])
            rows.append([day, hhmm, e["home"], e["away"]])
    return sorted(rows)


def export(store, fx, errors, new):
    year = current_season()
    comps = {}
    for name, slug in COMPETITIONS.items():
        rows = sorted((r for r in store["matches"].values() if r["slug"] == slug and r["got"] == 1
                       and not r.get("et") and r["season"] >= year - (2 if name in CUPS else 1)), key=lambda r: r["date"])
        teams = sorted({r["home"] for r in rows} | {r["away"] for r in rows})
        refs = sorted({r["ref"] for r in rows if r.get("ref")})
        ti, ri = {t: i for i, t in enumerate(teams)}, {x: i for i, x in enumerate(refs)}
        m = []
        for r in rows:
            vals = []
            for col in ORDER:
                if col == "G":
                    vals += [_n(r.get("hg")), _n(r.get("ag"))]
                else:
                    vals += [_n(r["h"].get(col)), _n(r["a"].get(col))]
            m.append([rome_day(r["date"])[0], ti[r["home"]], ti[r["away"]], ri.get(r["ref"], -1)] + vals)
        comps[name] = dict(slug=slug, cup=name in CUPS, teams=teams, refs=refs, m=m, fx=fx.get(name, []))
    doc = dict(version=1, updated=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               last_ok=store.get("last_ok"), new=new, errors=errors[:8], comps=comps)
    txt = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).replace("],[", "],\n[")
    os.makedirs(DATA, exist_ok=True)
    dest = OUT if PLAIN else ENC
    tmp = dest + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write((txt if PLAIN else encrypt_text(txt, PASSWORD)) + "\n")
    os.replace(tmp, dest)
    return doc


def main():
    if not PLAIN and not PASSWORD:
        print("ERRORE: manca la password. Su GitHub: Settings > Secrets and variables > Actions > "
              "New repository secret, nome MATCHLAB_PASSWORD.", flush=True)
        return 1
    t0 = time.time()
    deadline = t0 + MAX_SECONDS
    log = lambda s: print(s, flush=True)
    year, store, errors, new, fx = current_season(), load_store(), [], 0, {}
    hard = 0  # problemi veri (rete, ESPN, tempo scaduto); le "note" non contano
    log(f"Archivio: {len(store['matches'])} partite")
    # prima l'essenziale (stagione corrente e precedente + calendario), poi lo storico facoltativo delle coppe:
    # se ESPN blocca, a restare indietro è lo storico, non i dati che servono ogni giorno
    for name, slug in COMPETITIONS.items():
        for y in (year, year - 1):
            try:
                n, errs, seen = sync_season(store, slug, y, deadline, log)
                new += n
                errors += [f"{name} {y}: {e}" for e in errs]
                hard += len(errs)
                got = [r for r in store["matches"].values() if r["slug"] == slug and r["season"] == y]
                if got and n == 0 and all(r["got"] == 2 for r in got) and seen:
                    errors.append(f"{name} {y}: ESPN non fornisce le statistiche attese (campi visti: {sorted(seen)[:8]})")
            except Exception as e:
                errors.append(f"{name} {y}: {str(e)[:120]}")
                hard += 1
        try:
            fx[name] = fixtures(slug)
        except Exception as e:
            errors.append(f"{name} calendario: {str(e)[:100]}")
            fx[name] = []
            hard += 1
        save_store(store)
    for name, slug in COMPETITIONS.items():
        if name not in CUPS:
            continue
        if _PAUSE["blocked"]:
            log(f"Storico {name} {year - 2}: rimandato (ESPN sta bloccando le richieste)")
            continue
        try:   # facoltativo: i problemi qui si scrivono nel log ma non allarmano la pagina
            n, errs, _ = sync_season(store, slug, year - 2, deadline, log, max_days=180)
            new += n
            for e in errs:
                log(f"  nota storico {name} {year - 2}: {e}")
        except Exception as e:
            log(f"  nota storico {name} {year - 2}: {str(e)[:120]}")
        save_store(store)
    if hard == 0:
        store["last_ok"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    save_store(store)
    doc = export(store, fx, errors, new)
    log(f"Formato date ESPN: {mode_text()}")
    log(f"Fatto in {time.time() - t0:.0f}s: {new} partite nuove, {len(errors)} avvisi")
    for e in errors:
        log("  AVVISO: " + e)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # ultima rete di sicurezza: la pagina deve poter mostrare l'errore
        print("ERRORE:", exc, flush=True)
        try:
            s = load_store()
            export(s, {}, [f"Errore interno: {str(exc)[:150]}"], 0)
        except Exception:
            pass
        sys.exit(0)
