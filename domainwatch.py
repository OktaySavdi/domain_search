#!/usr/bin/env python3
"""Dunyanin en degerli/unlu domainlerini izler, bitise yakin ntfy bildirimi yollar."""
import argparse
import configparser
import csv
import datetime as dt
import io
import json
import math
import queue
import re
import socket
import sqlite3
import sys
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LISTS, DATA = ROOT / "lists", ROOT / "data"
TRANCO_URL = "https://tranco-list.eu/top-1m.csv.zip"
BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"
UA = "domain-watch/1.0"
UTC = dt.timezone.utc
DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]$")
# CDN/DNS/telemetri gibi altyapi alan adlari: trafigi yuksek, isim degeri dusuk
INFRA_RE = re.compile(r"cdn|dns|akam|edge|static|cloudfront|servers|apis?$|metric|analytic|track|sdk|syndication|usercontent|traffic|gvt|img")

SCHEMA = """
CREATE TABLE IF NOT EXISTS domains(
  domain TEXT PRIMARY KEY, score REAL, rank INTEGER, source TEXT, active INTEGER DEFAULT 1,
  added TEXT, seen INTEGER DEFAULT 0, expires TEXT, status TEXT DEFAULT '', checked TEXT, error TEXT,
  alert_state TEXT DEFAULT '', alert_expires TEXT, alert_level INTEGER,
  error_since TEXT, error_alerted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def log(*a):
    print(*a, flush=True)


def load_config():
    cfg = configparser.ConfigParser()
    if not cfg.read(ROOT / "config.ini", encoding="utf-8"):
        sys.exit("config.ini bulunamadi")
    return cfg


def open_db(path=None):
    DATA.mkdir(exist_ok=True)
    db = sqlite3.connect(str(path or DATA / "domains.db"), timeout=60)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    cols = {c[1] for c in db.execute("PRAGMA table_info(domains)")}
    for col, kind in (("error_since", "TEXT"), ("error_alerted", "INTEGER DEFAULT 0")):
        if col not in cols:  # eski veritabanini yukselt
            db.execute(f"ALTER TABLE domains ADD COLUMN {col} {kind}")
    return db


def get_meta(db, key):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, value))


def fetch(url, timeout=60, limit=100_000_000, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit)


def fetch_cached(url, name, max_age=0):
    """Indirir; indirilemezse son basarili kopyayi kullanir. max_age (sn) icindeki kopya yeniden indirilmez."""
    path = DATA / name
    if max_age and path.exists() and time.time() - path.stat().st_mtime < max_age:
        return path.read_bytes()
    try:
        body = fetch(url)
        if name.endswith(".zip"):
            zipfile.ZipFile(io.BytesIO(body)).namelist()
        else:
            json.loads(body)
        path.write_bytes(body)
    except Exception as e:
        if not path.exists():
            raise
        log(f"UYARI: {url} alinamadi ({e}); onbellek kullaniliyor")
    return path.read_bytes()


# ---------------------------------------------------------------- liste

def read_list(name):
    path = LISTS / name
    if not path.exists():
        return []
    lines = (l.split("#")[0].strip().lower() for l in path.read_text(encoding="utf-8").splitlines())
    return [l for l in lines if DOMAIN_RE.match(l)]


def score(domain, rank, premium):
    """Un (trafik sirasi, 0-100) + isim kalitesi (uzunluk, uzanti, jenerik kelime)."""
    name, tld = domain.split(".", 1)
    s = 100 * (1 - math.log10(rank) / 6) if rank else 0
    s += 15 if tld == "com" else 5 if tld in ("org", "net", "io", "ai", "co") else 0
    n = len(name)
    s += 20 if n <= 3 else 12 if n <= 5 else 6 if n <= 7 else -5 if n > 14 else 0
    if re.search(r"[\d-]", name) and n > 3:
        s -= 15
    if INFRA_RE.search(name):
        s -= 20
    if premium:
        s += 40
    return round(s, 2)


def refresh(db, cfg):
    size, pool = cfg.getint("list", "size"), cfg.getint("list", "pool")
    bad_tlds = set(cfg.get("list", "exclude_tlds").split())
    excluded = set(read_list("exclude.txt"))
    brands = set(read_list("brands.txt")) - excluded  # buyuk sirketler: siradan bagimsiz hep izlenir
    premium = set(read_list("premium.txt")) | brands
    watch = [d for d in read_list("watchlist.txt") if d not in excluded]
    ranks = {}
    with zipfile.ZipFile(io.BytesIO(fetch_cached(TRANCO_URL, "tranco.zip", 6 * 3600))) as z:
        with z.open(z.namelist()[0]) as f:
            for i, row in enumerate(csv.reader(io.TextIOWrapper(f, "utf-8")), 1):
                if len(row) != 2 or not row[0].isdigit():
                    continue
                d = row[1].strip().lower()
                if (i <= pool or d in premium) and DOMAIN_RE.match(d):
                    ranks[d] = int(row[0])
    if len(ranks) < min(pool, 1000) // 2:
        raise RuntimeError("Tranco listesi beklenenden kucuk, guncelleme iptal")

    old = {r["domain"]: r for r in db.execute("SELECT * FROM domains WHERE active=1")}
    soon = (dt.datetime.now(UTC) + dt.timedelta(days=45)).isoformat()
    scored = {}
    for d in (set(ranks) | premium) - excluded:
        if d.rsplit(".", 1)[1] not in bad_tlds:
            scored[d] = score(d, ranks.get(d), d in premium)
    # Mevcut uyelere +5: gunluk siralama oynamalari listeyi surekli degistirmesin
    top = sorted(scored, key=lambda d: (-(scored[d] + (5 if d in old else 0)), d))[:size]
    keep = set(top) | set(watch) | (premium - excluded)  # premium, brands'i de icerir
    # Bitisi yakin veya kritik durumdaki bir domain, siradan dusse bile izlenmeye devam eder
    for d, r in old.items():
        if d not in excluded and r["source"] != "watch" and (
                r["alert_state"] or (r["expires"] and r["expires"] < soon)):
            keep.add(d)

    now = dt.date.today().isoformat()
    for d in keep:
        src = "watch" if d in watch else "brand" if d in brands else "premium" if d in premium else "tranco"
        db.execute(
            "INSERT INTO domains(domain,score,rank,source,added) VALUES(?,?,?,?,?) "
            "ON CONFLICT(domain) DO UPDATE SET score=excluded.score, rank=excluded.rank, "
            "source=excluded.source, active=1",
            (d, scored.get(d, score(d, ranks.get(d), d in premium)), ranks.get(d), src, now))
    removed = set(old) - keep
    db.executemany("UPDATE domains SET active=0 WHERE domain=?", [(d,) for d in removed])
    db.commit()
    log(f"Liste: {len(keep)} domain, +{len(keep - set(old))} yeni, -{len(removed)} cikan")


# ---------------------------------------------------------------- RDAP / WHOIS

class LookupFailed(Exception):
    pass


EXPIRY_RE = re.compile(
    r"^[ \t]*\[?(?:registry expiry date|registrar registration expiration date|expiration date|expiration time|"
    r"expiry date|expire date|expire-date|domain expires|expires on|expires|expire|paid-till|"
    r"renewal date|validity|valid until|state)\]?[ .]*:?[ \t]*(.+)$", re.I | re.M)
NOTFOUND_RE = re.compile(
    r"^\W*(no match\b|not found|no entries found|no data found|no object found|domain not found|"
    r"the queried object does not exist|domain name not found|no matching record|"
    r"(domain )?status:\s*(free|available)\s*$)|is available for registration", re.I | re.M)
DATE_PATTERNS = [
    (re.compile(r"(\d{4})[-/.]\s?(\d{1,2})[-/.]\s?(\d{1,2})"), "ymd"),
    (re.compile(r"(\d{4})(\d{2})(\d{2})(?!\d)"), "ymd"),
    (re.compile(r"(\d{4})-([A-Za-z]{3})-(\d{1,2})"), "ymd"),
    (re.compile(r"(\d{1,2})[-/. ]+([A-Za-z]{3})[a-z]*[-/. ]+(\d{4})"), "dmy"),
    (re.compile(r"(\d{1,2})[-/.]\s?(\d{1,2})[-/.]\s?(\d{4})"), "dmy"),
]
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def parse_date(text):
    for rx, order in DATE_PATTERNS:
        m = rx.search(text)
        if not m:
            continue
        a, mon, c = m.groups()
        y, d = (a, c) if order == "ymd" else (c, a)
        try:
            mon = int(mon) if mon.isdigit() else MONTHS.index(mon.lower()[:3]) + 1
            parsed = dt.datetime(int(y), mon, int(d), tzinfo=UTC)
        except ValueError:
            continue
        t = re.search(r"[T ](\d{2}):(\d{2}):(\d{2})", text[m.end():])
        if t and int(t[1]) < 24:
            parsed = parsed.replace(hour=int(t[1]), minute=int(t[2]), second=min(int(t[3]), 59))
        return parsed.isoformat()
    return None


def norm_status(s):
    """'pendingDelete https://...' ve 'pending delete' ayni bicime gelsin."""
    s = s.split("http")[0].split("(")[0].strip()
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s).lower()


def parse_whois(text):
    """-> (found, expires, statuses)"""
    expires = next((d for d in map(parse_date, EXPIRY_RE.findall(text)) if d), None)
    if not expires and NOTFOUND_RE.search(text):
        return False, None, []
    statuses = [norm_status(s) for s in re.findall(r"^\s*(?:domain )?status:\s*(\S.*)$", text, re.I | re.M)]
    if not expires and not statuses:
        raise LookupFailed("WHOIS yaniti anlasilamadi: " + " ".join(text.split())[:80])
    return True, expires, statuses


def whois_query(server, query, timeout):
    with socket.create_connection((server, 43), timeout) as s:
        s.settimeout(timeout)
        s.sendall((query + "\r\n").encode())
        chunks, total = [], 0
        while total < 200_000:
            c = s.recv(4096)
            if not c:
                break
            chunks.append(c)
            total += len(c)
    return b"".join(chunks).decode("utf-8", "replace")


class Resolver:
    def __init__(self, cfg):
        self.timeout, self.delay = cfg.getfloat("check", "timeout"), cfg.getfloat("check", "delay")
        self.rdap = {}
        for tlds, urls in json.loads(fetch_cached(BOOTSTRAP_URL, "rdap.json", 86400))["services"]:
            url = next((u for u in urls if u.startswith("https")), urls[0])
            for t in tlds:
                self.rdap[t] = url.rstrip("/")
        self.whois = {}

    def server(self, domain):
        """Ayni sunucuya giden sorgular ayni kuyrukta, sirayla islenir."""
        tld = domain.rsplit(".", 1)[1]
        return self.rdap.get(tld, "whois:" + tld).split("/domain")[0]

    def whois_server(self, tld):
        if tld not in self.whois:
            m = re.search(r"^whois:\s*(\S+)", whois_query("whois.iana.org", tld, self.timeout), re.M)
            self.whois[tld] = m[1] if m else None
        return self.whois[tld]

    def via_rdap(self, base, domain):
        for attempt in range(3):
            try:
                data = json.loads(fetch(f"{base}/domain/{domain}", self.timeout, 5_000_000,
                                        {"Accept": "application/rdap+json"}))
                break
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return False, None, []
                if e.code not in (429, 502, 503) or attempt == 2:
                    raise LookupFailed(f"RDAP HTTP {e.code}")
                wait = e.headers.get("Retry-After", "")
                time.sleep(min(int(wait), 120) if wait.isdigit() else 15 * (attempt + 1))
            except (OSError, ValueError) as e:
                if attempt == 2:
                    raise LookupFailed(f"RDAP: {e}")
                time.sleep(3)
        expires = next((parse_date(e.get("eventDate", "")) for e in data.get("events", [])
                        if e.get("eventAction") == "expiration"), None)
        return True, expires, [norm_status(s) for s in data.get("status", [])]

    def via_whois(self, domain):
        tld = domain.rsplit(".", 1)[1]
        try:
            server = self.whois_server(tld)
            if not server:
                raise LookupFailed(f".{tld} icin WHOIS sunucusu yok")
            return parse_whois(whois_query(server, domain + ("/e" if tld == "jp" else ""), self.timeout))
        except OSError as e:
            raise LookupFailed(f"WHOIS: {e}")

    def lookup(self, domain):
        base = self.rdap.get(domain.rsplit(".", 1)[1])
        if not base:
            return self.via_whois(domain)
        try:
            result = self.via_rdap(base, domain)
        except LookupFailed:
            return self.via_whois(domain)
        if result[0] and not result[1]:  # kayitli ama RDAP tarih vermiyor
            try:
                w = self.via_whois(domain)
                if w[0] and w[1]:
                    return True, w[1], result[2] or w[2]
            except LookupFailed:
                pass
        return result

    def lookup_many(self, domains):
        queues = defaultdict(list)
        for d in domains:
            queues[self.server(d)].append(d)

        results = queue.Queue()

        def work(items):
            for d in items:
                try:
                    results.put((d, self.lookup(d), None))
                except Exception as e:
                    results.put((d, None, str(e) or repr(e)))
                time.sleep(self.delay)

        with ThreadPoolExecutor(16) as ex:
            for q in queues.values():
                ex.submit(work, q)
            for _ in range(sum(map(len, queues.values()))):
                yield results.get()


MASS_LIMIT = 3  # ayni anda bu kadar domain beklenmedik sekilde bosta gorunurse ariza sayilir


def check(db, resolver, domains, recheck_wait=30):
    """-> (hata sayisi, ariza suphesiyle bekletilen domainler)"""
    known = {r["domain"]: r for r in db.execute("SELECT domain, seen, status FROM domains")}
    missing, held, errors = [], [], 0
    today = dt.date.today().isoformat()

    def save(d, res, err):
        now = dt.datetime.now(UTC).isoformat(timespec="seconds")
        if err:
            db.execute("UPDATE domains SET error=?, error_since=coalesce(error_since,?) WHERE domain=?",
                       (err[:200], today, d))
        else:
            found, expires, statuses = res
            db.execute("UPDATE domains SET seen=max(seen,?), expires=?, status=?, checked=?, error=NULL, "
                       "error_since=NULL, error_alerted=0 WHERE domain=?",
                       (int(found), expires, ", ".join(sorted(set(statuses))) if found else "available", now, d))
        db.commit()  # sonuclar aninda gorunsun, veritabani kilitli kalmasin

    for d, res, err in resolver.lookup_many(domains):
        if res and not res[0]:
            if known[d]["seen"]:
                missing.append(d)  # yanlis alarm olmasin: ikinci kez dogrula
            else:
                save(d, None, "Kayit bulunamadi (hic kayitli gorulmedi)")
            continue
        errors += bool(err)
        save(d, res, err)
    if missing:
        time.sleep(recheck_wait)
        confirmed = []
        for d, res, err in resolver.lookup_many(missing):
            if res and not res[0]:
                confirmed.append(d)
            else:
                errors += bool(err)
                save(d, res, err)
        # Silinme asamasinda olmayan birden cok domain ayni anda bosta gorunuyorsa bu buyuk
        # ihtimalle kayit sunucusu arizasidir: "bosa dustu" demek yerine beklet.
        surprise = [d for d in confirmed
                    if not {"pending delete", "available"} & set((known[d]["status"] or "").split(", "))]
        if len(surprise) >= MASS_LIMIT:
            held = surprise
        for d in confirmed:
            if d in held:
                save(d, None, "Olasi kayit sunucusu arizasi: beklenmedik sekilde kayitsiz gorundu")
            else:
                save(d, (False, None, []), None)
    log(f"Kontrol: {len(domains)} domain, {errors} hata" + (f", {len(held)} bekletilen" if held else ""))
    return errors, held


# ---------------------------------------------------------------- bildirim

STATES = {
    "available": ("BOŞA DÜŞTÜ, kayıt edilebilir olabilir", 5),
    "pending delete": ("silinmek üzere (~5 gün içinde boşa düşer)", 5),
    "redemption period": ("süresi doldu, kurtarma döneminde (~30 gün)", 5),
    "hold": ("askıya alındı (hold)", 4),
}


def critical_state(status):
    parts = status.split(", ")
    for s in ("available", "pending delete", "redemption period"):
        if s in parts:
            return s
    return "hold" if {"client hold", "server hold"} & set(parts) else ""


def days_left(expires, now=None):
    return math.floor((dt.datetime.fromisoformat(expires) - (now or dt.datetime.now(UTC))).total_seconds() / 86400)


def threshold_for(days, thresholds):
    return min((t for t in thresholds if days <= t), default=None)


def notify(cfg, title, message, priority=3, tags="", click=None):
    payload = {"topic": cfg.get("ntfy", "topic"), "title": title, "message": message, "priority": priority,
               "tags": [t for t in tags.split(",") if t]}
    if click:
        payload["click"] = click
    headers = {"User-Agent": UA, "Content-Type": "application/json"}
    if cfg.get("ntfy", "token", fallback=""):
        headers["Authorization"] = "Bearer " + cfg.get("ntfy", "token")
    req = urllib.request.Request(cfg.get("ntfy", "server").rstrip("/") + "/",
                                 json.dumps(payload).encode(), headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read()
        except OSError:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def chunk(lines, limit=3500):
    """ntfy mesaj siniri 4096 bayt."""
    out, size = [], 0
    for line in lines:
        n = len(line.encode()) + 1
        if out and size + n > limit:
            yield "\n".join(out)
            out, size = [], 0
        out.append(line)
        size += n
    if out:
        yield "\n".join(out)


def _send_state(cfg, send, enabled, r, state):
    d = r["domain"]
    # Kapali turler bildirilmez ama durum yine kaydedilir ("pending delete" -> "pending")
    if (state or r["alert_state"]).split()[0] not in enabled:
        return
    if state:
        text, prio = STATES[state]
        send(cfg, f"{d}: {text}", f"Durum: {r['status']}\nBitiş: {(r['expires'] or 'bilinmiyor')[:10]}\n"
             f"Skor: {r['score']}", prio, "rotating_light", f"https://lookup.icann.org/en/lookup?name={d}")
    else:
        send(cfg, f"{d}: normale döndü", f"Önceki durum: {r['alert_state']}", 2, "white_check_mark")


def send_alerts(db, cfg, send=notify):
    thresholds = [int(x) for x in cfg.get("check", "thresholds").split()]
    enabled = set(cfg.get("ntfy", "alerts", fallback="available pending redemption hold expiry").split())
    rows = db.execute("SELECT * FROM domains WHERE active=1 AND seen=1 ORDER BY score DESC").fetchall()

    # 1) Durum degisiklikleri: her biri ayri bildirim
    for r in rows:
        state = critical_state(r["status"] or "")
        if state == (r["alert_state"] or ""):
            continue
        d, old = r["domain"], r["alert_state"] or ""
        # Once kaydet, sonra gonder: ayni anda calisan iki kontrol ayni bildirimi iki kez yollamasin
        claimed = db.execute("UPDATE domains SET alert_state=? WHERE domain=? AND alert_state=?", (state, d, old))
        db.commit()
        if not claimed.rowcount:
            continue
        try:
            _send_state(cfg, send, enabled, r, state)
        except Exception:
            db.execute("UPDATE domains SET alert_state=? WHERE domain=?", (old, d))  # sonraki calismada tekrar dene
            db.commit()
            raise

    # 2) Bitise yaklasanlar: gunluk tek (gerekirse bolunmus) ozet
    due = []
    for r in rows if "expiry" in enabled else []:
        if not r["expires"] or critical_state(r["status"] or ""):
            continue
        days = days_left(r["expires"])
        level = threshold_for(days, thresholds)
        if level is None or (r["alert_expires"] == r["expires"] and r["alert_level"] is not None
                             and r["alert_level"] <= level):
            continue
        due.append((days, -r["score"], r, level))
    if due:
        due.sort(key=lambda x: x[:2])
        lines = [f"{r['domain']} – " + (f"{days} gün" if days >= 0 else "süresi geçti") + f" ({r['expires'][:10]})"
                 for days, _, r, _ in due]
        for part in chunk(lines):
            send(cfg, f"{len(due)} domainin bitişi yaklaşıyor", part, 4 if due[0][0] <= 7 else 3, "hourglass")
        for _, _, r, level in due:
            db.execute("UPDATE domains SET alert_expires=?, alert_level=? WHERE domain=?",
                       (r["expires"], level, r["domain"]))
        db.commit()
    return len(due)


def report_stuck(db, cfg, send=notify, days=3):
    """Gunlerdir sorgulanamayan domainleri bir kez bildirir (sorgu duzelince sifirlanir)."""
    limit = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    rows = db.execute("SELECT domain, error FROM domains WHERE active=1 AND error IS NOT NULL AND error_alerted=0 "
                      "AND error_since<=? ORDER BY score DESC", (limit,)).fetchall()
    if rows:
        for part in chunk([f"{r['domain']}: {r['error'][:70]}" for r in rows]):
            send(cfg, f"{len(rows)} domain {days}+ gündür sorgulanamıyor", part, 3, "warning")
        db.executemany("UPDATE domains SET error_alerted=1 WHERE domain=?", [(r["domain"],) for r in rows])
        db.commit()
    return len(rows)


def heartbeat(db, cfg, send=notify):
    """Basarili calismadan sonra: dis izleme servisine ping + aylik/haftalik "calisiyorum" mesaji."""
    url = cfg.get("health", "ping_url", fallback="").strip()
    if url:
        try:
            fetch(url, 15)
        except Exception as e:
            log(f"UYARI: ping gonderilemedi: {e}")
    today = dt.date.today()
    day, month = cfg.get("report", "weekly_day", fallback="").strip(), today.strftime("%Y-%m")
    weekly = bool(day) and today.weekday() == int(day) and get_meta(db, "weekly") != today.isoformat()
    monthly = cfg.getboolean("report", "monthly", fallback=True) and get_meta(db, "monthly") != month
    if not (weekly or monthly):
        return
    total, errs, dying = db.execute(
        "SELECT count(*), sum(error IS NOT NULL), sum(alert_state IN ('pending delete','redemption period')) "
        "FROM domains WHERE active=1").fetchone()
    send(cfg, "Domain takibi çalışıyor",
         f"İzlenen: {total} domain\nSorgulanamayan: {errs or 0}\nSilinme sürecinde: {dying or 0}\n\n"
         + ("Bu mesaj ayda bir gelir; gelmezse sistem durmuş demektir." if monthly else "Haftalık özet."),
         2, "white_check_mark")
    set_meta(db, "weekly", today.isoformat())
    set_meta(db, "monthly", month)
    db.commit()


# ---------------------------------------------------------------- komutlar

def cmd_run(db, cfg, args):
    try:
        try:
            refresh(db, cfg)
        except Exception as e:
            if not db.execute("SELECT 1 FROM domains WHERE active=1").fetchone():
                raise
            log(f"UYARI: liste guncellenemedi, eski listeyle devam: {e}")
        domains = [r[0] for r in db.execute("SELECT domain FROM domains WHERE active=1 ORDER BY score DESC")]
        errors, held = check(db, Resolver(cfg), domains)
        send_alerts(db, cfg)
        if held:
            notify(cfg, f"{len(held)} domain aynı anda kayıtsız göründü",
                   "Büyük ihtimalle kayıt sunucusu arızası; boşa düştü bildirimi gönderilmedi. Elle kontrol et:\n"
                   + "\n".join(held[:40]), 4, "warning")
        if errors > len(domains) * 0.3:
            notify(cfg, "Domain takibi: çok fazla sorgu hatası", f"{errors}/{len(domains)} domain sorgulanamadı.",
                   4, "warning")
        report_stuck(db, cfg)
        heartbeat(db, cfg)
    except Exception as e:
        traceback.print_exc()
        notify(cfg, "Domain takibi çalışırken hata aldı", repr(e)[:500], 4, "warning")
        sys.exit(1)


def cmd_watch(db, cfg, args, send=notify, recheck_wait=10):
    """Silinmek uzere olan domainleri sik kontrol eder (10 dakikada bir calisir, yoksa hemen cikar)."""
    domains = [r[0] for r in db.execute(
        "SELECT domain FROM domains WHERE active=1 AND seen=1 "
        "AND (', ' || status || ', ') LIKE '%, pending delete, %'")]
    if domains:
        check(db, Resolver(cfg), domains, recheck_wait)
        send_alerts(db, cfg, send)


def show(rows):
    for r in rows:
        left = f"{days_left(r['expires']):>5} gun  {r['expires'][:10]}" if r["expires"] else f"{'-':>21}"
        print(f"{r['domain']:<32}{left}  skor {r['score']:>6}  {r['source']:<8}{r['error'] or r['status']}")


def cmd_list(db, cfg, args):
    show(db.execute("SELECT * FROM domains WHERE active=1 ORDER BY score DESC LIMIT ?", (args.n,)))
    total = db.execute("SELECT count(*) FROM domains WHERE active=1").fetchone()[0]
    if args.n < total:
        print(f"... toplam {total} domain izleniyor; hepsi icin: list -n {total}")


def cmd_upcoming(db, cfg, args):
    until = (dt.datetime.now(UTC) + dt.timedelta(days=args.days)).isoformat()
    show(db.execute("SELECT * FROM domains WHERE active=1 AND expires<? ORDER BY expires", (until,)))


def cmd_check(db, cfg, args):
    found, expires, statuses = Resolver(cfg).lookup(args.domain.lower())
    print("Kayitli" if found else "KAYITLI DEGIL", "| bitis:", expires or "yayinlanmiyor", "|", ", ".join(statuses))


def edit_lists(domain, add_to, remove_from):
    domain = domain.strip().lower()
    if not DOMAIN_RE.match(domain):
        sys.exit(f"Gecersiz domain: {domain}")
    path = LISTS / remove_from
    if path.exists():
        path.write_text("".join(l for l in path.read_text(encoding="utf-8").splitlines(True)
                                if l.split("#")[0].strip().lower() != domain), encoding="utf-8")
    if domain not in read_list(add_to):
        with open(LISTS / add_to, "a", encoding="utf-8") as f:
            f.write(domain + "\n")
    return domain


def cmd_add(db, cfg, args):
    d = edit_lists(args.domain, "watchlist.txt", "exclude.txt")
    db.execute("INSERT INTO domains(domain,score,source,added) VALUES(?,?,'watch',?) "
               "ON CONFLICT(domain) DO UPDATE SET active=1, source='watch'",
               (d, score(d, None, False), dt.date.today().isoformat()))
    db.commit()
    check(db, Resolver(cfg), [d])
    show(db.execute("SELECT * FROM domains WHERE domain=?", (d,)))


def cmd_exclude(db, cfg, args):
    d = edit_lists(args.domain, "exclude.txt", "watchlist.txt")
    db.execute("UPDATE domains SET active=0 WHERE domain=?", (d,))
    db.commit()
    print(d, "artik izlenmiyor")


def cmd_test(db, cfg, args):
    notify(cfg, "Domain takibi hazır", "Test bildirimi: ntfy bağlantısı çalışıyor.", 3, "white_check_mark")
    print("Gonderildi:", cfg.get("ntfy", "server").rstrip("/") + "/" + cfg.get("ntfy", "topic"))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="gunluk is: liste guncelle + kontrol et + bildir").set_defaults(f=cmd_run)
    sub.add_parser("watch", help="silinmek uzere olanlari hemen kontrol et").set_defaults(f=cmd_watch)
    s = sub.add_parser("list", help="izlenen domainler (skora gore)")
    s.add_argument("-n", type=int, default=50)
    s.set_defaults(f=cmd_list)
    s = sub.add_parser("upcoming", help="bitisi yaklasanlar")
    s.add_argument("--days", type=int, default=60)
    s.set_defaults(f=cmd_upcoming)
    for name, f, h in (("check", cmd_check, "tek domain sorgula"), ("add", cmd_add, "her zaman izle"),
                       ("exclude", cmd_exclude, "asla izleme")):
        s = sub.add_parser(name, help=h)
        s.add_argument("domain")
        s.set_defaults(f=f)
    sub.add_parser("test", help="test bildirimi yolla").set_defaults(f=cmd_test)
    args = p.parse_args()
    args.f(open_db(), load_config(), args)


if __name__ == "__main__":
    main()
