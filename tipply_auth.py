"""
Autoryzacja, trwałość sesji i obejście Cloudflare dla Tipply.

Warstwy pozyskiwania sesji (od najbardziej niezawodnej):
1. Firefox — ciasteczka w plaintext, odczyt przez kopię lub read-only
2. Chromium — DPAPI (v10/v11) oraz v20 (app-bound), z rozpoznaniem braku klucza
3. Chrome DevTools Protocol — przeglądarka odszyfrowuje i rozwiązuje challenge sama

Warstwy transportu (od najbardziej odpornej na Cloudflare):
1. curl_cffi (impersonacja TLS/JA3 jak Chrome)
2. cloudscraper
3. requests
"""

import os
import glob
import json
import base64
import sqlite3
import shutil
import tempfile
import ctypes
from ctypes import wintypes
import subprocess
import platform
import pathlib
import time
import random
import threading
import requests

PROXY = "https://proxy.tipply.pl"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
CDP_PORT = 9222
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"

APP_ORIGIN = "https://app.tipply.pl"
WEB_ORIGIN = "https://tipply.pl"

IS_WINDOWS = platform.system() == "Windows"

# --- parametry odświeżania ---
REFRESH_MIN = 25
REFRESH_MAX = 300
REFRESH_START = 120
KEEPALIVE_EVERY = 90
BAD_TOKEN_COOLDOWN = 180

CF_COOKIES = ("cf_clearance", "__cf_bm", "cf_chl_2", "cf_chl_prog", "cf_chl_seq", "_cfuvid")
WANTED = ("auth_token",) + CF_COOKIES

CHROMIUM_EXES = [
    r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
    r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
    r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
    r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
    r"%PROGRAMFILES%\BraveSoftware\Brave-Browser\Application\brave.exe",
    r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
]

CHROMIUM_DATA_DIRS = [
    (r"%LOCALAPPDATA%\Google\Chrome\User Data", "Chrome"),
    (r"%LOCALAPPDATA%\Microsoft\Edge\User Data", "Edge"),
    (r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data", "Brave"),
    (r"%APPDATA%\Opera Software\Opera Stable", "Opera"),
    (r"%LOCALAPPDATA%\Vivaldi\User Data", "Vivaldi"),
]

BROWSER_IMAGES = {
    "chrome.exe": "Chrome",
    "msedge.exe": "Edge",
    "brave.exe": "Brave",
    "vivaldi.exe": "Vivaldi",
    "opera.exe": "Opera",
}


# ==========================================
# TRANSPORT
# ==========================================

try:
    from curl_cffi import requests as _curl
    _HAS_CURL = True
except Exception:
    _HAS_CURL = False

try:
    import cloudscraper as _cloudscraper
    _HAS_CLOUDSCRAPER = True
except Exception:
    _HAS_CLOUDSCRAPER = False

_curl_session = None
_cs_session = None
_req_session = None


def _get_engine():
    global _curl_session, _cs_session, _req_session
    if _HAS_CURL:
        if _curl_session is None:
            _curl_session = _curl.Session(impersonate="chrome124")
        return "curl", _curl_session
    if _HAS_CLOUDSCRAPER:
        if _cs_session is None:
            _cs_session = _cloudscraper.create_scraper(
                browser={"browser": "chrome", "platform": "windows", "mobile": False})
        return "cloudscraper", _cs_session
    if _req_session is None:
        _req_session = requests.Session()
    return "requests", _req_session


def transport_name():
    if _HAS_CURL:
        return "curl_cffi"
    if _HAS_CLOUDSCRAPER:
        return "cloudscraper"
    return "requests"


def browser_headers(extra=None, referer=None, accept=None):
    h = {
        "User-Agent": UA,
        "Accept": accept or "application/json, text/plain, */*",
        "Accept-Language": "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7",
        "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-site",
        "Origin": APP_ORIGIN,
        "Referer": referer or APP_ORIGIN + "/",
        "Priority": "u=1, i",
        "DNT": "1",
    }
    if extra:
        h.update(extra)
    return h


def send(method, url, *, headers=None, cookies=None, params=None, json_body=None,
         data=None, timeout=8, stream=False):
    kind, engine = _get_engine()
    h = dict(headers or {})
    if kind == "requests":
        for k in ("sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform", "Priority"):
            h.pop(k, None)
        h["Accept-Encoding"] = "gzip, deflate"

    kw = {"headers": h, "timeout": timeout, "allow_redirects": True}
    if cookies:
        kw["cookies"] = cookies
    if params:
        kw["params"] = params
    if json_body is not None:
        kw["json"] = json_body
    if data is not None:
        kw["data"] = data
    if stream:
        kw["stream"] = True

    try:
        return engine.request(method, url, **kw)
    except Exception:
        return None


# ==========================================
# DPAPI / AES
# ==========================================

class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ('cbData', wintypes.DWORD),
        ('pbData', ctypes.POINTER(ctypes.c_byte))
    ]


def _dpapi_decrypt(encrypted_bytes):
    if not IS_WINDOWS:
        return None
    try:
        buf = ctypes.create_string_buffer(encrypted_bytes, len(encrypted_bytes))
        blob_in = DATA_BLOB(len(encrypted_bytes), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
        blob_out = DATA_BLOB()
        if ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
            res = ctypes.string_at(blob_out.pbData, blob_out.cbData)
            ctypes.windll.kernel32.LocalFree(blob_out.pbData)
            return res
    except Exception:
        pass
    return None


def _aes_gcm_decrypt(key, encrypted_value):
    if not key:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return AESGCM(key).decrypt(encrypted_value[3:15], encrypted_value[15:], None).decode("utf-8", "replace")
    except Exception:
        return None


def _local_state_keys(local_state_path):
    """Zwraca (klucz legacy, klucz app-bound). None = brak lub nieodszyfrowany."""
    legacy = app_bound = None
    if not os.path.exists(local_state_path):
        return legacy, app_bound
    try:
        with open(local_state_path, "r", encoding="utf-8") as f:
            os_crypt = (json.load(f) or {}).get("os_crypt", {})
        enc = os_crypt.get("encrypted_key")
        if enc:
            raw = base64.b64decode(enc)
            if raw.startswith(b"DPAPI"):
                legacy = _dpapi_decrypt(raw[5:])
        enc_ab = os_crypt.get("app_bound_encrypted_key")
        if enc_ab:
            raw_ab = base64.b64decode(enc_ab)
            if raw_ab.startswith(b"APPB"):
                app_bound = _dpapi_decrypt(raw_ab[4:])
    except Exception:
        pass
    return legacy, app_bound


def _decrypt_cookie(keys, encrypted_value):
    legacy, app_bound = keys
    if encrypted_value.startswith((b"v10", b"v11")):
        return _aes_gcm_decrypt(legacy, encrypted_value)
    if encrypted_value.startswith(b"v20"):
        return _aes_gcm_decrypt(app_bound, encrypted_value)
    return None


# ==========================================
# ODCZYT BAZ SQLITE (blokady, WAL)
# ==========================================

def _ro_uri(db_path):
    try:
        return pathlib.Path(db_path).resolve().as_uri() + "?mode=ro"
    except Exception:
        return "file:" + str(db_path).replace("\\", "/") + "?mode=ro"


def _copy_db(db_path):
    """Kopia bazy razem z -wal/-shm. Ponawia przy blokadzie."""
    last = None
    for attempt in range(3):
        tmp_dir = None
        try:
            tmp_dir = tempfile.mkdtemp(prefix="tbck_")
            tmp = os.path.join(tmp_dir, os.path.basename(db_path))
            shutil.copyfile(db_path, tmp)
            for suffix in ("-wal", "-shm", "-journal"):
                src = db_path + suffix
                if os.path.exists(src):
                    try:
                        shutil.copyfile(src, tmp + suffix)
                    except Exception:
                        pass
            return tmp_dir, tmp
        except Exception as e:
            last = e
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            time.sleep(0.25 * (attempt + 1))
    raise last if last else OSError("kopia nieudana")


def _query_db(db_path, sql, args):
    """
    Wykonuje zapytanie: najpierw na kopii (widzi WAL), potem read-only na oryginale.
    Zwraca listę krotek. Rzuca wyjątek tylko gdy oba warianty zawiodą.
    """
    last = None
    for mode in ("copy", "ro"):
        tmp_dir = None
        con = None
        try:
            if mode == "copy":
                tmp_dir, target = _copy_db(db_path)
            else:
                target = _ro_uri(db_path)
            con = sqlite3.connect(target, uri=(mode == "ro"), timeout=4)
            con.text_factory = bytes
            rows = con.execute(sql, args).fetchall()
            con.close()
            con = None
            if rows:
                return rows
        except Exception as e:
            last = e
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
    if last:
        raise last
    return []


def _dec(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


# ==========================================
# 1. FIREFOX
# ==========================================

def _firefox_profile_dirs():
    for base in (os.path.expandvars(r"%APPDATA%\Mozilla\Firefox\Profiles"),
                 os.path.expanduser("~/.mozilla/firefox"),
                 os.path.expanduser("~/Library/Application Support/Firefox/Profiles")):
        if not os.path.isdir(base):
            continue
        for prof in sorted(glob.glob(os.path.join(base, "*"))):
            if os.path.isdir(prof):
                yield prof


def firefox_available():
    return any(True for _ in _firefox_profile_dirs())


def _firefox_cookies(names, reasons=None):
    """Zwraca dict nazwa->wartość. Powody niepowodzeń trafiają do reasons."""
    out = {}
    wanted = tuple(names)
    placeholders = ",".join("?" for _ in wanted)
    profiles = list(_firefox_profile_dirs())

    if not profiles:
        if reasons is not None:
            reasons.append("brak profilu Firefoksa")
        return out

    for prof in profiles:
        db = os.path.join(prof, "cookies.sqlite")
        if not os.path.exists(db):
            continue
        try:
            rows = _query_db(
                db,
                f"SELECT name, value FROM moz_cookies WHERE host LIKE ? "
                f"AND name IN ({placeholders}) AND value != '' ORDER BY lastAccessed DESC",
                ("%tipply%",) + wanted)
        except Exception as e:
            if reasons is not None:
                reasons.append(f"{os.path.basename(prof)}: odczyt nieudany ({type(e).__name__})")
            continue
        for name, value in rows:
            name = _dec(name)
            value = _dec(value)
            if name not in out and value:
                out[name] = value.strip()

    if not out and reasons is not None:
        reasons.append("brak ciasteczek Tipply w profilach")
    return out


# ==========================================
# 2. CHROMIUM / DPAPI
# ==========================================

def _chromium_cookie_dbs(user_data_path):
    patterns = [
        os.path.join(user_data_path, "*", "Network", "Cookies"),
        os.path.join(user_data_path, "*", "Cookies"),
        os.path.join(user_data_path, "Network", "Cookies"),
    ]
    seen = []
    for p in patterns:
        for db in glob.glob(p):
            if db not in seen:
                seen.append(db)
    return seen


def _chromium_cookies(names, reasons=None):
    """Zwraca (dict nazwa->wartość, nazwa przeglądarki)."""
    out = {}
    wanted = tuple(names)
    placeholders = ",".join("?" for _ in wanted)

    for raw_path, browser in CHROMIUM_DATA_DIRS:
        data_dir = os.path.expandvars(raw_path)
        if not os.path.isdir(data_dir):
            continue

        keys = _local_state_keys(os.path.join(data_dir, "Local State"))
        has_legacy, has_ab = bool(keys[0]), bool(keys[1])
        if not has_legacy and not has_ab:
            if reasons is not None:
                reasons.append(f"{browser}: brak klucza DPAPI w Local State")
            continue

        dbs = _chromium_cookie_dbs(data_dir)
        if not dbs:
            if reasons is not None:
                reasons.append(f"{browser}: brak bazy ciasteczek")
            continue

        v20_blocked = 0
        for db in dbs:
            try:
                rows = _query_db(
                    db,
                    f"SELECT name, value, encrypted_value FROM cookies WHERE host_key LIKE ? "
                    f"AND name IN ({placeholders}) ORDER BY last_access_utc DESC",
                    ("%tipply%",) + wanted)
            except Exception as e:
                if reasons is not None:
                    reasons.append(f"{browser}: odczyt nieudany ({type(e).__name__})")
                continue

            for cname, value, enc in rows:
                cname = _dec(cname)
                value = _dec(value)
                if cname in out:
                    continue
                if value:
                    out[cname] = value.strip()
                    continue
                if not enc:
                    continue
                if isinstance(enc, str):
                    enc = enc.encode("latin-1", "ignore")
                if enc.startswith(b"v20") and not has_ab:
                    v20_blocked += 1
                    continue
                dec = _decrypt_cookie(keys, enc)
                if dec:
                    out[cname] = dec.strip()
                elif enc.startswith(b"v20"):
                    v20_blocked += 1

        if v20_blocked and not out:
            if reasons is not None:
                reasons.append(f"{browser}: {v20_blocked} ciasteczek v20 (app-bound) — użyj trybu DevTools")
        elif out:
            return out, browser

    return out, None


# ==========================================
# 3. DEVTOOLS PROTOCOL
# ==========================================

def cdp_available():
    try:
        return requests.get(f"{CDP_URL}/json/version", timeout=1.5).status_code == 200
    except Exception:
        return False


def browser_running():
    names = list(BROWSER_IMAGES.keys())
    try:
        out = subprocess.run(["tasklist"], capture_output=True, text=True, timeout=6).stdout.lower()
        return [n for n in names if n in out]
    except Exception:
        try:
            out = subprocess.run(["pgrep", "-af", "chrome|chromium|msedge|brave|vivaldi|opera"],
                                 capture_output=True, text=True, timeout=6).stdout.lower()
            return [n for n in names if n.split(".")[0] in out]
        except Exception:
            return []


def _running_exe(image):
    for exe in CHROMIUM_EXES:
        path = os.path.expandvars(exe)
        if os.path.basename(path).lower() == image.lower() and os.path.exists(path):
            return path
    return None


def launch_with_cdp(wait=12):
    """Uruchamia przeglądarkę z portem debugowania. Nie zamyka istniejącej."""
    if cdp_available():
        return "już działa"
    for image in browser_running():
        path = _running_exe(image)
        if not path:
            continue
        try:
            subprocess.Popen(
                [path, f"--remote-debugging-port={CDP_PORT}", "--remote-allow-origins=*",
                 "--restore-last-session"],
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        except Exception:
            continue
        deadline = time.time() + wait
        while time.time() < deadline:
            if cdp_available():
                return os.path.basename(path)
            time.sleep(0.4)
    return None


def relaunch_with_cdp(wait=25):
    """
    Zamyka uruchomioną przeglądarkę i startuje ją ponownie z portem debugowania.
    Sesja jest odtwarzana, więc logowanie zostaje.
    """
    running = browser_running()
    for image in running:
        try:
            if IS_WINDOWS:
                subprocess.run(["taskkill", "/F", "/IM", image], capture_output=True, timeout=12)
            else:
                subprocess.run(["pkill", "-f", image.split(".")[0]], capture_output=True, timeout=12)
        except Exception:
            pass

    if running:
        time.sleep(2.5)

    for image in running or list(BROWSER_IMAGES.keys()):
        path = _running_exe(image)
        if not path:
            continue
        try:
            subprocess.Popen(
                [path, f"--remote-debugging-port={CDP_PORT}", "--remote-allow-origins=*",
                 "--restore-last-session"],
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        except Exception:
            continue
        deadline = time.time() + wait
        while time.time() < deadline:
            if cdp_available():
                return os.path.basename(path)
            time.sleep(0.4)
    return None


def _pick_target(navigate):
    url = f"{CDP_URL}/json/new?{WEB_ORIGIN}/" if navigate else f"{CDP_URL}/json/new?about:blank"
    for opener in (requests.put, requests.get):
        try:
            r = opener(url, timeout=5)
            if r.status_code == 200:
                return r.json(), True
        except Exception:
            pass

    try:
        pages = [t for t in requests.get(f"{CDP_URL}/json/list", timeout=5).json()
                 if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        if pages:
            return pages[0], False
    except Exception:
        pass
    return None, False


def _read_cookies_ws(ws, deadline):
    """Czyta ciasteczka Tipply, aż pojawi się auth_token albo minie deadline."""
    out = {}
    try:
        ws.send(json.dumps({"id": 1, "method": "Network.enable"}))
        mid = 2
        while time.time() < deadline:
            ws.send(json.dumps({"id": mid, "method": "Network.getAllCookies"}))
            ws.send(json.dumps({"id": mid + 1, "method": "Storage.getCookies"}))
            answered = set()
            stop_by = time.time() + 1.6
            while time.time() < stop_by and len(answered) < 2:
                msg = json.loads(ws.recv())
                rid = msg.get("id")
                if rid in (mid, mid + 1) and "result" in msg:
                    answered.add(rid)
                    for c in msg["result"].get("cookies", []):
                        if "tipply" not in (c.get("domain") or "").lower():
                            continue
                        name, value = c.get("name"), c.get("value")
                        if name and value and name not in out:
                            out[name] = value
            mid += 2
            if out.get("auth_token") and out.get("cf_clearance"):
                break
            time.sleep(0.4)
    except Exception:
        pass
    return out


def cdp_harvest(wait=20, navigate=True, reasons=None):
    """
    Prosi przeglądarkę o ciasteczka Tipply przez CDP.
    Przy navigate=True otwiera tipply.pl i czeka, aż przeglądarka rozwiąże challenge.
    Zwraca dict nazwa->wartość.
    """
    try:
        import websocket
    except ImportError:
        if reasons is not None:
            reasons.append("brak websocket-client")
        return {}

    if not cdp_available():
        if not launch_with_cdp():
            if reasons is not None:
                reasons.append("port debugowania zamknięty — użyj „Tryb DevTools”")
            return {}
        if reasons is not None:
            reasons.append("uruchomiono przeglądarkę z portem debugowania")

    target, created = _pick_target(navigate)
    if not target:
        if reasons is not None:
            reasons.append("brak celu CDP (przeglądarka nie wystawia kart)")
        return {}

    ws = None
    cookies = {}
    try:
        ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=12,
                                         suppress_origin=True)
        try:
            ws.send(json.dumps({"id": 900, "method": "Page.enable"}))
            if navigate:
                ws.send(json.dumps({"id": 901, "method": "Page.navigate",
                                    "params": {"url": f"{WEB_ORIGIN}/"}}))
        except Exception:
            pass
        time.sleep(1.2)
        cookies = _read_cookies_ws(ws, time.time() + wait)
    except Exception as e:
        if reasons is not None:
            reasons.append(f"połączenie CDP nieudane ({type(e).__name__})")
    finally:
        if ws:
            try:
                ws.close()
            except Exception:
                pass
        if created:
            try:
                requests.get(f"{CDP_URL}/json/close/{target['id']}", timeout=3)
            except Exception:
                pass

    if reasons is not None:
        if cookies.get("auth_token"):
            reasons.append("ciasteczka pobrane przez CDP")
        elif cookies:
            reasons.append("CDP widzi ciasteczka, ale nie auth_token — zaloguj się w oknie")
        else:
            reasons.append("CDP nie zwrócił ciasteczek Tipply")
    return cookies


def cdp_fetch_token(wait=20):
    return cdp_harvest(wait=wait, navigate=True).get("auth_token")


# ==========================================
# SESJA
# ==========================================

def _is_cf_challenge(resp):
    if resp is None:
        return False
    code = resp.status_code
    headers = resp.headers or {}
    server = (headers.get("server") or "").lower()
    if code in (403, 429) and ("cloudflare" in server or headers.get("cf-ray") or headers.get("cf-mitigated")):
        return True
    if code in (503, 1020) and ("cloudflare" in server or headers.get("cf-ray")):
        return True
    return False


class TipplySession:
    """
    Trzyma token i ciasteczka Cloudflare, wymienia je i podtrzymuje sesję.

    Odświeżanie jest adaptacyjne, bo czas życia tokenu nie jest znany:
    po sukcesie interwał rośnie, po niepowodzeniu spada. Tokeny, które zawiodły,
    idą do kwarantanny, ale pula z innych źródeł jest nadal próbowana.
    """

    def __init__(self, state_cb=None, token_cb=None, allow_cdp=True):
        self._lock = threading.RLock()
        self._pool = []
        self._cf = {}
        self._cf_ts = 0.0
        self._interval = REFRESH_START
        self._last_refresh = 0.0
        self._last_validate = 0.0
        self._valid = False
        self._allow_cdp = allow_cdp
        self._state_cb = state_cb
        self._token_cb = token_cb
        self._keepalive = None
        self._keepalive_stop = threading.Event()

    def _emit(self, kind, text):
        if self._state_cb:
            try:
                self._state_cb(kind, text)
            except Exception:
                pass

    @property
    def token(self):
        with self._lock:
            now = time.time()
            live = [e for e in self._pool if e["bad_until"] <= now]
            if not live:
                return None
            live.sort(key=lambda e: e["ts"], reverse=True)
            return live[0]["token"]

    @property
    def cf_ready(self):
        with self._lock:
            return bool(self._cf.get("cf_clearance"))

    def state(self):
        with self._lock:
            return {
                "token": bool(self.token),
                "valid": self._valid,
                "cf": self.cf_ready,
                "interval": int(self._interval),
                "pool": len(self._pool),
                "transport": transport_name(),
            }

    # --- zbieranie ---

    def _store(self, token, source):
        if not token:
            return False
        token = token.strip()
        if not token:
            return False
        with self._lock:
            for e in self._pool:
                if e["token"] == token:
                    e["ts"] = time.time()
                    e["bad_until"] = 0
                    e["source"] = source or e["source"]
                    return False
            self._pool.append({"token": token, "source": source or "?", "ts": time.time(), "bad_until": 0})
            self._pool.sort(key=lambda e: e["ts"], reverse=True)
            del self._pool[8:]
        if self._token_cb:
            try:
                self._token_cb(token, source)
            except Exception:
                pass
        return True

    def _store_cf(self, cookies):
        if not cookies:
            return
        with self._lock:
            for name, value in cookies.items():
                if name in CF_COOKIES and value:
                    self._cf[name] = value
            if self._cf:
                self._cf_ts = time.time()

    def diagnose(self, allow_cdp=None):
        """
        Sprawdza każde źródło i zwraca listę {'source','state','detail'}.
        state: ok / warn / fail / skip. Nie rusza sieci poza CDP.
        """
        allow_cdp = self._allow_cdp if allow_cdp is None else allow_cdp
        report = []
        report.append({"source": "Transport", "state": "ok" if _HAS_CURL else ("warn" if _HAS_CLOUDSCRAPER else "warn"),
                       "detail": transport_name() + ("" if _HAS_CURL else " — brak curl_cffi")})

        ff_reasons = []
        ff = _firefox_cookies(WANTED, ff_reasons)
        if ff.get("auth_token"):
            report.append({"source": "Firefox", "state": "ok", "detail": "token znaleziony"})
        elif firefox_available():
            report.append({"source": "Firefox", "state": "fail", "detail": "; ".join(ff_reasons) or "brak tokenu"})
        else:
            report.append({"source": "Firefox", "state": "skip", "detail": "brak profilu"})

        ch_reasons = []
        ch, browser = _chromium_cookies(WANTED, ch_reasons)
        if ch.get("auth_token"):
            report.append({"source": browser or "Chromium", "state": "ok", "detail": "token znaleziony"})
        elif any(os.path.isdir(os.path.expandvars(p)) for p, _ in CHROMIUM_DATA_DIRS):
            report.append({"source": "Chromium", "state": "fail", "detail": "; ".join(ch_reasons) or "brak tokenu"})
        else:
            report.append({"source": "Chromium", "state": "skip", "detail": "brak instalacji"})

        if not allow_cdp:
            report.append({"source": "DevTools", "state": "skip", "detail": "wyłączone"})
        elif cdp_available():
            report.append({"source": "DevTools", "state": "ok", "detail": "port 9222 otwarty"})
        else:
            running = browser_running()
            if running:
                report.append({"source": "DevTools", "state": "warn",
                               "detail": f"{', '.join(running)} bez portu — użyj „Tryb DevTools”"})
            else:
                report.append({"source": "DevTools", "state": "warn",
                               "detail": "przeglądarka zamknięta — start przez CDP"})
        return report

    def harvest(self, allow_cdp=None):
        """Zbiera tokeny i ciasteczka CF ze wszystkich źródeł. Zwraca źródła tokenów."""
        allow_cdp = self._allow_cdp if allow_cdp is None else allow_cdp
        sources = []

        ff = _firefox_cookies(WANTED)
        if ff.get("auth_token") and self._store(ff["auth_token"], "Firefox"):
            sources.append("Firefox")
        self._store_cf(ff)

        ch, browser = _chromium_cookies(WANTED)
        if ch.get("auth_token") and self._store(ch["auth_token"], browser or "Chromium"):
            sources.append(browser or "Chromium")
        self._store_cf(ch)

        if allow_cdp and (not sources or not self.cf_ready):
            cdp = cdp_harvest(navigate=True)
            if cdp.get("auth_token") and self._store(cdp["auth_token"], "CDP"):
                sources.append("CDP")
            self._store_cf(cdp)

        return sources

    # --- walidacja i odświeżanie ---

    def validate(self, token=None):
        token = token or self.token
        if not token:
            return False
        r = send("GET", f"{PROXY}/user", headers=self._headers(token), cookies=self._cookies(token), timeout=6)
        if r is None:
            return False
        if _is_cf_challenge(r):
            self._emit("cf", "⚠️ Cloudflare blokuje walidację — odświeżam clearance.")
            return False
        return r.status_code == 200

    def refresh(self, force=False, allow_cdp=None):
        """Wymienia token i clearance. Zwraca (ok, komunikat, źródło)."""
        with self._lock:
            if not force and (time.time() - self._last_refresh) < self._interval:
                return bool(self.token), "Świeżo odświeżone.", None
            self._last_refresh = time.time()

        sources = self.harvest(allow_cdp=allow_cdp)
        if self.cf_ready:
            self._emit("cf", "✅ Cloudflare clearance aktywny.")

        candidates = [e for e in self._pool if e["bad_until"] <= time.time()]
        for entry in candidates[:4]:
            if self.validate(entry["token"]):
                with self._lock:
                    entry["ts"] = time.time()
                    entry["bad_until"] = 0
                    self._valid = True
                    self._interval = min(self._interval * 1.5, REFRESH_MAX)
                return True, f"✅ Sesja aktywna ({entry['source']})", entry["source"]
            with self._lock:
                entry["bad_until"] = time.time() + BAD_TOKEN_COOLDOWN

        with self._lock:
            self._valid = False
            self._interval = max(self._interval * 0.5, REFRESH_MIN)

        if not self._pool:
            if not self.cf_ready:
                return False, "❌ Brak sesji i brak Cloudflare clearance. Zaloguj się w przeglądarce.", None
            return False, "❌ Nie udało się pobrać sesji. Zaloguj się w przeglądarce albo wklej token.", None

        if sources:
            return False, "⚠️ Token znaleziony, ale wygasł. Zaloguj się ponownie na tipply.pl.", sources[0]
        return False, "❌ Wszystkie znalezione tokeny są nieaktywne.", None

    def _maybe_refresh(self):
        if self._valid and (time.time() - self._last_validate) < self._interval:
            return
        self.refresh(force=False)

    def adopt(self, token, source="ręcznie"):
        self._store(token, source)
        if self.validate(token):
            self._valid = True
            self._last_validate = time.time()
            self.refresh(force=True, allow_cdp=self._allow_cdp)
            return True
        return False

    # --- nagłówki i ciasteczka ---

    def _cookies(self, token=None):
        with self._lock:
            jar = dict(self._cf)
        if token:
            jar["auth_token"] = token
        return jar

    def _headers(self, token=None, extra=None, referer=None, accept=None):
        h = browser_headers(extra=extra, referer=referer, accept=accept)
        jar = self._cookies(token)
        if jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        return h

    # --- żądania ---

    def request(self, method, url, *, params=None, json_body=None, data=None, timeout=8,
                stream=False, extra_headers=None, referer=None, accept=None, allow_cdp=None):
        if url.startswith("/"):
            url = PROXY + url

        for attempt in range(4):
            self._maybe_refresh()
            token = self.token
            headers = self._headers(token, extra=extra_headers, referer=referer, accept=accept)
            r = send(method, url, headers=headers, params=params, json_body=json_body,
                     data=data, timeout=timeout, stream=stream)
            if r is None:
                if attempt >= 1:
                    time.sleep(0.5 + attempt)
                continue

            if _is_cf_challenge(r):
                self._emit("cf", f"⚠️ Cloudflare challenge ({r.status_code}) — odświeżam clearance.")
                self.refresh(force=True, allow_cdp=True)
                continue

            if r.status_code == 401:
                with self._lock:
                    for e in self._pool:
                        if e["token"] == token:
                            e["bad_until"] = time.time() + BAD_TOKEN_COOLDOWN
                    self._valid = False
                    self._interval = REFRESH_MIN
                self._emit("auth", "⚠️ Token odrzucony (401) — wymieniam.")
                self.refresh(force=True, allow_cdp=True)
                continue

            if r.status_code in (429, 503) and attempt < 3:
                time.sleep(1.0 + attempt * 1.5)
                continue

            if r.status_code == 200:
                with self._lock:
                    self._valid = True
                    self._last_validate = time.time()
                    self._interval = min(self._interval * 1.2, REFRESH_MAX)
            return r

        return None

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    # --- keep-alive ---

    def start_keepalive(self):
        if self._keepalive and self._keepalive.is_alive():
            return
        self._keepalive_stop.clear()
        self._keepalive = threading.Thread(target=self._keepalive_loop, daemon=True)
        self._keepalive.start()

    def _keepalive_loop(self):
        while not self._keepalive_stop.is_set():
            if self._keepalive_stop.wait(KEEPALIVE_EVERY + random.uniform(0, 12)):
                break
            if not self.token:
                continue
            r = self.get("/user", timeout=6)
            if r is not None and r.status_code == 200:
                with self._lock:
                    self._valid = True
                    self._last_validate = time.time()
                    self._interval = min(self._interval * 1.15, REFRESH_MAX)
            else:
                with self._lock:
                    self._valid = False
                    self._interval = REFRESH_MIN
                self.refresh(force=True, allow_cdp=True)

    def stop(self):
        self._keepalive_stop.set()

    # --- profil ---

    def profile(self):
        token = self.token
        if not token:
            return None
        data = {}
        r = self.get("/user/profile", timeout=5)
        if r is not None and r.status_code == 200:
            try:
                prof = r.json() or {}
            except Exception:
                prof = {}
            data["google_avatar_url"] = prof.get("google_avatar_url")
            data["avatar"] = prof.get("avatar")
        r = self.get("/user", timeout=5)
        if r is not None and r.status_code == 200:
            try:
                user = r.json() or {}
            except Exception:
                user = {}
            data["username"] = user.get("username")
            data["id"] = user.get("id")
        return data or None

    # --- e-maile ---

    def tips_page(self, limit=50):
        r = self.get(f"/user/tips?limit={limit}", timeout=6)
        if r is None or r.status_code != 200:
            return []
        try:
            return r.json() or []
        except Exception:
            return []

    def prefetch_recent_emails(self, limit=50):
        out = {}
        for t in self.tips_page(limit):
            email = t.get("email")
            if not (isinstance(email, str) and "@" in email):
                continue
            for key in (t.get("id"), t.get("payment_id")):
                if key:
                    out[str(key).strip()] = email.strip()
        return out

    def fetch_real_email(self, tip_id=None, payment_id=None, nickname=None,
                         amount_pln=None, max_attempts=4):
        if not self.token:
            return None

        ids = [str(x).strip() for x in (tip_id, payment_id) if x]
        target = _normalize_nick(nickname)
        delays = [0, 0.6, 1.2, 2.0]

        for attempt in range(min(max_attempts, len(delays))):
            if delays[attempt]:
                time.sleep(delays[attempt])

            tips = self.tips_page()
            if not tips and attempt == 0:
                continue

            for t in tips:
                t_id = str(t.get("id", "")).strip()
                t_pid = str(t.get("payment_id", "")).strip()

                matched = any(i and (i == t_id or i == t_pid) for i in ids)
                if not matched and target and target == _normalize_nick(t.get("nickname", "")):
                    try:
                        t_amount = float(t.get("amount", 0)) / 100.0
                    except (TypeError, ValueError):
                        t_amount = -1
                    matched = amount_pln is None or abs(t_amount - float(amount_pln)) < 0.05

                if matched:
                    email = t.get("email")
                    if isinstance(email, str) and "@" in email:
                        return email.strip()
        return None


# ==========================================
# ZGODNOŚĆ WSTECZ
# ==========================================

_default_session = None


def get_default_session():
    global _default_session
    if _default_session is None:
        _default_session = TipplySession()
    return _default_session


def _auth_headers(auth_token):
    return get_default_session()._headers(auth_token)


def validate_token(auth_token):
    return get_default_session().validate(auth_token)


def scan_cookie_stores():
    ff = _firefox_cookies(("auth_token",))
    if ff.get("auth_token"):
        return ff["auth_token"], "Firefox"
    ch, browser = _chromium_cookies(("auth_token",))
    if ch.get("auth_token"):
        return ch["auth_token"], browser or "Chromium"
    return None, None


def find_tipply_auth_token_in_browsers():
    return scan_cookie_stores()[0]


def resolve_best_token(allow_cdp=False):
    session = get_default_session()
    ok, msg, source = session.refresh(force=True, allow_cdp=allow_cdp)
    if ok:
        return session.token, source
    token, src = scan_cookie_stores()
    if token:
        return token, src
    return None, None


def get_tipply_user_profile(auth_token):
    session = get_default_session()
    if auth_token:
        session._store(auth_token, "profil")
    return session.profile()


import unicodedata


def _normalize_nick(nick):
    if not nick:
        return ""
    nfd = unicodedata.normalize("NFKD", str(nick).strip().lower())
    return "".join(c for c in nfd if not unicodedata.combining(c))


def prefetch_recent_emails(auth_token, limit=50):
    session = get_default_session()
    if auth_token:
        session._store(auth_token, "prefetch")
    return session.prefetch_recent_emails(limit)


def fetch_real_email_from_tipply(auth_token, tip_id=None, payment_id=None, nickname=None,
                                 amount_pln=None, max_attempts=4):
    session = get_default_session()
    if auth_token:
        session._store(auth_token, "historia")
    return session.fetch_real_email(tip_id=tip_id, payment_id=payment_id, nickname=nickname,
                                    amount_pln=amount_pln, max_attempts=max_attempts)
