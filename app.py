"""Voltigo authenticated control panel for Allegro and HomeScreen integrations.
All sensitive configuration comes from Railway environment variables.
"""
import csv
import io
import json
import os
import secrets
import threading
import time
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse

import requests
from allegro_throttle import install as install_allegro_throttle
install_allegro_throttle()
from flask import Flask, jsonify, redirect, render_template_string, request, session, url_for

CLIENT_ID = os.getenv("ALLEGRO_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("ALLEGRO_CLIENT_SECRET", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
SESSION_KEY = os.getenv("FLASK_SECRET_KEY", "")
FEED_URL = os.getenv("HOMESCREEN_CSV_URL", "").strip()
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
TOKEN_FILE = DATA_DIR / "allegro_tokens.json"
HEADERS = {"User-Agent": "VoltigoTemporary/1.0"}
AUTH_BASE = "https://allegro.pl/auth/oauth"
API_BASE = "https://api.allegro.pl"
LOCK = threading.Lock()
PENDING = None

if not SESSION_KEY or not ADMIN_PASSWORD:
    raise RuntimeError("Missing Railway variables ADMIN_PASSWORD or FLASK_SECRET_KEY")

app = Flask(__name__)
app.secret_key = SESSION_KEY
app.config.update(
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=32768,
    PERMANENT_SESSION_LIFETIME=3600 * 8,
)
DATA_DIR.mkdir(parents=True, exist_ok=True)

STYLE = """
*{box-sizing:border-box}body{font:16px system-ui,Arial,sans-serif;background:#0d1624;color:#eef6ff;margin:0;padding:18px}
main{max-width:760px;margin:auto}header{display:flex;align-items:center;justify-content:space-between}
h1{font-size:30px;margin:12px 0 4px}h2{font-size:19px;margin:0 0 12px}
p{line-height:1.55}.muted{color:#a7bfd3}.box{background:#19283b;border:1px solid #34506b;border-radius:16px;padding:20px;margin:18px 0}
button,.action{border:0;background:#f47a19;color:white;border-radius:10px;padding:12px 16px;font-size:16px;font-weight:700;cursor:pointer;text-decoration:none;display:inline-block}
button:disabled{opacity:.55}.ghost{color:#9edbff}.code{font-size:28px;letter-spacing:3px;font-weight:800}
pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:300px;overflow:auto;background:#0e1929;padding:14px;border-radius:12px;font-size:13px}
input{display:block;width:100%;padding:14px;font-size:17px;border-radius:9px;margin:12px 0;background:#eef3f8;border:1px solid #899eb0}
.ok{color:#79e5b3}.warn{color:#ffd47d}.hidden{display:none}
"""
PANEL = """
<!doctype html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Voltigo — Centrum integracji</title><style>""" + STYLE + """</style></head>
<body><main><header><div><h1>Voltigo</h1><p class="muted">Tymczasowe centrum integracji</p></div><a class="ghost" href="/logout">Wyloguj</a></header>
<section class="box"><h2>Allegro / voltigotech</h2><p id="a">Sprawdzam połączenie...</p>
<button id="go" onclick="auth()">Połącz konto Allegro</button>
<div id="approve" class="hidden"><p>Otwórz Allegro i zatwierdź dostęp dla VoltigoSystem:</p>
<a class="action" id="link" target="_blank" rel="noopener noreferrer">Otwórz Allegro</a>
<p>Kod:</p><p class="code" id="code"></p><p class="muted" id="progress"></p></div></section>
<section class="box"><h2>Hurtownie</h2><p><a class="action" href="/suppliers">HomeScreen / 4KOM / TelForceOne</a></p><p class="muted">Oddzielne katalogi, synchronizacja i kontrola gotowości.</p></section><section class="box"><h2>HomeScreen / produkty</h2><p><a class="action" href="/homescreen">Połącz automatyczne zamówienia HomeScreen</a></p><p class="muted">Bezpieczny podgląd danych hurtowni. Nie wystawia ofert.</p><p><a class="action" href="/catalog">Otwórz pełny katalog produktów</a></p>
<button onclick="preview()">Sprawdź produkty</button><pre id="feed">Jeszcze nie sprawdzano.</pre></section>
<section class="box"><h2>Model biznesowy</h2><p><a class="action" href="/business">Rentowność i strategia cenowa</a></p><p class="muted">Audyt kosztów i prowizji — bez automatycznych zmian cen.</p></section><section class="box"><h2>Centrum dowodzenia</h2><p><a class="action" href="/monitor">Liczba aktywnych ofert na Allegro, ceny, kolejka i zamówienia</a></p><p class="muted">Dane na żywo z Allegro, Lokalny nadzór co 5 sekund; potwierdzenia Allegro co minutę.</p></section>
<section class="box"><h2>Oferty Allegro</h2><p><a class="action" href="/offers">Wszystkie aukcje i tempo wystawiania</a></p><p><a class="action" href="/orders">Zamówienia — automatyczny odbiór</a></p><p><a class="action" href="/auto">Automatyczne wystawianie — kolejka</a></p><p><a class="action" href="/allegro">Przygotowanie i kontrola wystawiania</a></p></section><section class="box"><h2>Status wdrożenia</h2><p id="config">Odczytuję...</p>
<p class="muted">Import pełnego katalogu, reguły cenowe, automatyzacja ofert i zamówień to osobne etapy. Nic nie jest publikowane bez sprawdzenia konfiguracji.</p></section>
</main><script>
let timer;
async function api(url, method='GET'){const res=await fetch(url,{method,headers:{'X-Requested-With':'Voltigo','Accept':'application/json'}});const data=await res.json(); if(!res.ok)throw Error(data.error||'Błąd serwera');return data}
async function status(){try{const d=await api('/api/status');document.getElementById('a').textContent=d.connected?'Połączono z Allegro — '+(d.login||'konto sprzedawcy'):'Allegro jeszcze niepołączone';document.getElementById('config').textContent='Allegro API: '+(d.allegro_configured?'gotowe do autoryzacji':'brakuje danych')+' | HomeScreen CSV: '+(d.feed_configured?'skonfigurowany':'brak adresu')+' | Zapis tokenów: '+(d.persistent_data?'na serwerze':'niedostępny');document.getElementById('go').disabled=!d.allegro_configured}catch(e){document.getElementById('a').textContent=e.message}}
async function auth(){const b=document.getElementById('go');b.disabled=true;try{const d=await api('/api/device/start','POST');document.getElementById('approve').classList.remove('hidden');document.getElementById('code').textContent=d.user_code;document.getElementById('link').href=d.verification_uri_complete||d.verification_uri;document.getElementById('progress').textContent='Oczekiwanie na Twoją zgodę w Allegro';if(timer)clearInterval(timer);timer=setInterval(async()=>{try{const x=await api('/api/device/status');if(x.status==='connected'){clearInterval(timer);document.getElementById('approve').classList.add('hidden');await status()}else if(x.status==='error'){clearInterval(timer);document.getElementById('progress').textContent=x.message||'Autoryzacja nieudana'}}catch(e){document.getElementById('progress').textContent=e.message}},7000)}catch(e){alert(e.message)}finally{b.disabled=false}}
async function preview(){const p=document.getElementById('feed');p.textContent='Pobieram próbkę...';try{p.textContent=JSON.stringify(await api('/api/feed/preview','POST'),null,2)}catch(e){p.textContent=e.message}}
status();
</script></body></html>
"""
LOGIN = """
<!doctype html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Voltigo — logowanie</title><style>""" + STYLE + """</style></head><body><main>
<div class="box"><h1>Voltigo</h1><p class="muted">Panel administratora</p>
<form method="post"><label for="password">Hasło panelu</label><input id="password" type="password" name="password" autocomplete="current-password" required>
<button type="submit">Zaloguj</button></form><p class="warn">{{ error }}</p></div></main></body></html>
"""


def protected(fn):
    @wraps(fn)
    def inner(*args, **kwargs):
        if not session.get("admin"):
            if request.path.startswith("/api/"):
                return jsonify(error="Zaloguj się do panelu Voltigo"), 401
            return redirect(url_for("login"))
        if request.method == "POST" and request.headers.get("X-Requested-With") != "Voltigo":
            return jsonify(error="Niedozwolone żądanie"), 403
        return fn(*args, **kwargs)
    return inner


def oauth_post(endpoint, payload):
    return requests.post(f"{AUTH_BASE}/{endpoint}", data=payload,
                         auth=(CLIENT_ID, CLIENT_SECRET), timeout=20,
                         headers={**HEADERS, "Content-Type": "application/x-www-form-urlencoded"})


def read_tokens():
    try:
        return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_tokens(data):
    record = {"access_token": data["access_token"],
              "refresh_token": data["refresh_token"],
              "expires_at": int(time.time()) + int(data.get("expires_in", 3600)) - 90}
    tmp_path = TOKEN_FILE.with_suffix(".tmp")
    fd = os.open(tmp_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(record, f)
    os.replace(tmp_path, TOKEN_FILE)


def valid_token():
    t = read_tokens()
    if not t:
        return None
    if t.get("expires_at", 0) > time.time():
        return t.get("access_token")
    try:
        r = oauth_post("token", {"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
        r.raise_for_status()
        d = r.json()
        write_tokens(d)
        return d["access_token"]
    except (requests.RequestException, ValueError, KeyError, OSError):
        return None


@app.get("/health")
def health():
    return jsonify(ok=True)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        if secrets.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD):
            session.clear()
            session["admin"] = True
            session.permanent = True
            return redirect("/")
        error = "Nieprawidłowe hasło"
    return render_template_string(LOGIN, error=error)


@app.get("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.get("/")
@protected
def index():
    return render_template_string(PANEL)


@app.get("/api/status")
@protected
def status():
    configured = bool(CLIENT_ID and CLIENT_SECRET)
    result = {"allegro_configured": configured, "feed_configured": bool(FEED_URL),
              "persistent_data": DATA_DIR.is_dir(), "connected": False}
    if not configured:
        return jsonify(result)
    token = valid_token()
    if not token:
        return jsonify(result)
    try:
        r = requests.get(f"{API_BASE}/me", headers={**HEADERS,
                         "Authorization": f"Bearer {token}",
                         "Accept": "application/vnd.allegro.public.v1+json"}, timeout=16)
        if r.ok:
            result["connected"] = True
            result["login"] = r.json().get("login")
    except (requests.RequestException, ValueError):
        pass
    return jsonify(result)


@app.post("/api/device/start")
@protected
def device_start():
    global PENDING
    if not CLIENT_ID or not CLIENT_SECRET:
        return jsonify(error="Brak konfiguracji Allegro API na serwerze"), 400
    try:
        r = oauth_post("device", {"client_id": CLIENT_ID})
        r.raise_for_status()
        d = r.json()
        if any(k not in d for k in ("device_code", "user_code", "verification_uri")):
            return jsonify(error="Allegro nie zwróciło kodu autoryzacji"), 502
        with LOCK:
            PENDING = {"code": d["device_code"], "expires": time.time() + int(d.get("expires_in", 600)),
                       "interval": max(5, int(d.get("interval", 5))), "last": 0}
        return jsonify(user_code=d["user_code"], verification_uri=d["verification_uri"],
                       verification_uri_complete=d.get("verification_uri_complete"))
    except (requests.RequestException, ValueError):
        return jsonify(error="Nie mogę uzyskać kodu Allegro. Sprawdź dane API"), 502


@app.get("/api/device/status")
@protected
def device_status():
    global PENDING
    with LOCK:
        p = PENDING
        if p is None:
            return jsonify(status="error", message="Rozpocznij autoryzację ponownie")
        if p["expires"] < time.time():
            PENDING = None
            return jsonify(status="error", message="Kod wygasł")
        if time.time() - p["last"] < p["interval"]:
            return jsonify(status="waiting")
        p["last"] = time.time()
        code = p["code"]
    try:
        r = oauth_post("token", {"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                 "device_code": code})
        d = r.json()
        if r.status_code == 200 and "access_token" in d and "refresh_token" in d:
            write_tokens(d)
            with LOCK:
                PENDING = None
            return jsonify(status="connected")
        error = d.get("error")
        if error in ("authorization_pending", "slow_down"):
            if error == "slow_down":
                with LOCK:
                    if PENDING:
                        PENDING["interval"] += 5
            return jsonify(status="waiting")
        with LOCK:
            PENDING = None
        return jsonify(status="error", message="Allegro odmówiło autoryzacji lub kod wygasł")
    except (requests.RequestException, ValueError, OSError):
        return jsonify(status="error", message="Błąd połączenia z Allegro")


@app.post("/api/feed/preview")
@protected
def feed_preview():
    if not FEED_URL:
        return jsonify(error="Nie skonfigurowano adresu HomeScreen"), 400
    parsed = urlparse(FEED_URL)
    if parsed.scheme != "https" or parsed.hostname != "b2b.homescreen.pl":
        return jsonify(error="Dozwolony jest tylko bezpieczny adres HomeScreen"), 400
    try:
        with requests.get(FEED_URL, headers=HEADERS, timeout=40, stream=True) as resp:
            resp.raise_for_status()
            lines = []
            for n, line in enumerate(resp.iter_lines()):
                if line:
                    lines.append(line.decode("utf-8-sig", "replace"))
                if len(lines) >= 7 or n > 150:
                    break
        if not lines:
            return jsonify(error="Plik hurtowni jest pusty"), 502
        delimiter = ";" if lines[0].count(";") > lines[0].count(",") else ","
        rows = csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delimiter)
        samples = []
        for r in list(rows)[:5]:
            samples.append({str(k)[:60]: str(v)[:140] for k, v in r.items()})
        return jsonify(ok=True, columns=rows.fieldnames, preview=samples,
                       note="To tylko podgląd danych. Nie uruchomiono publikowania ofert.")
    except (requests.RequestException, UnicodeError, csv.Error):
        return jsonify(error="Nie udało się pobrać danych HomeScreen"), 502


def renew_permissions_once():
    """Refresh a seller OAuth token once after the scope change in Allegro Developer Apps."""
    marker = DATA_DIR / "scopes-20261208-refreshed"
    if marker.exists():
        return
    old = read_tokens()
    if not old or not old.get("refresh_token"):
        print("VOLTIGO_SCOPES: NO_PREVIOUS_AUTHORIZATION", flush=True)
        return
    try:
        res = oauth_post("token", {
            "grant_type": "refresh_token",
            "refresh_token": old["refresh_token"]
        })
        res.raise_for_status()
        write_tokens(res.json())
        marker.write_text("refreshed", encoding="utf-8")
        print("VOLTIGO_SCOPES: REFRESH_SUCCESS", flush=True)
    except (requests.RequestException, ValueError, KeyError, OSError):
        print("VOLTIGO_SCOPES: REFRESH_FAILED", flush=True)


renew_permissions_once()


# HomeScreen CSV: pełny import, lokalna baza produktów i synchronizacja okresowa.
from catalog import register_catalog
register_catalog(app, protected)


# Sprzedaż: bezpieczne szkice testowe i walidacja ofert.
from saleplan import register_sales
register_sales(app, protected, valid_token)


# Automatyczne przygotowywanie ofert z kontrolą duplikatów i stanów.
from autolister import register_autolister
register_autolister(app, protected, valid_token)


# Allegro: wykrywanie opłaconych zamówień bez przechowywania danych osobowych.
from orders import register_orders
register_orders(app, protected, valid_token)


# Aktywne oferty Voltigo: automatyczne odświeżanie stanów i minimalnej ceny.
from inventory import register_inventory
register_inventory(valid_token)


# Aktywuj tylko oferty zweryfikowane pod kątem marży, dostawy, GTIN i dostępności.
from autopublish import start as start_autopublish
start_autopublish(valid_token)


# Allegro -> HomeScreen REST Orders API: walidacja, przełączenie i panel klucza API.
from homescreen_orders import register_homescreen
register_homescreen(app, protected, valid_token)


# Read-only metrics: exact seller counts from Allegro and local operational data.
from monitoring import register_monitoring
register_monitoring(app, protected, valid_token)

from business_model import register_business
register_business(app, protected, valid_token)
from offers_dashboard import register_offers
register_offers(app, protected, valid_token)
from watchdog import start as start_watchdog
start_watchdog()

# Isolated gross-only 4KOM quote API; no publication side effects.
from fourkom import register_4kom
register_4kom(app, protected)

# Shared supplier preflight, deliberately separate from live publishing.
from supplier_routing import register_suppliers
register_suppliers(app, protected)

from supplier_catalog import register_supplier_catalog
register_supplier_catalog(app, protected)
from pricing import pricing_ready
print("VOLTIGO_PRICING_READINESS", pricing_ready(), flush=True)
print("VOLTIGO_WORKER_FLAGS", {k: os.getenv(k, "unset") == "1" for k in ("VOLTIGO_AUTO_DRAFTS", "VOLTIGO_AUTO_PUBLISH", "VOLTIGO_INVENTORY_SYNC")}, flush=True)
