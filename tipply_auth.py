"""
Autoryzacja i komunikacja z Tipply.
- Odczyt ciasteczek 'auth_token' z przeglądarek (Firefox, Chrome, Edge, Brave, Opera, Vivaldi)
- Weryfikacja sesji, profil, awatar
- Pobieranie prawdziwych adresów e-mail z historii wpłat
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
import time
import requests

PROXY = "https://proxy.tipply.pl"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:130.0)"

class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ('cbData', wintypes.DWORD),
        ('pbData', ctypes.POINTER(ctypes.c_byte))
    ]

def _dpapi_decrypt(encrypted_bytes):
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

def _get_chromium_keys(local_state_path):
    """Zwraca (klucz_legacy, klucz_app_bound) z Local State."""
    legacy = None
    app_bound = None
    if not os.path.exists(local_state_path):
        return legacy, app_bound
    try:
        with open(local_state_path, "r", encoding="utf-8") as f:
            local_state = json.load(f)
        os_crypt = local_state.get("os_crypt", {})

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

def _aes_gcm_decrypt(key, encrypted_value):
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = encrypted_value[3:15]
        payload = encrypted_value[15:]
        return AESGCM(key).decrypt(nonce, payload, None).decode("utf-8", "replace")
    except ImportError:
        return None
    except Exception:
        return None

def _decrypt_chromium_cookie(keys, encrypted_value):
    legacy, app_bound = keys
    if encrypted_value.startswith((b"v10", b"v11")):
        if not legacy:
            return None
        return _aes_gcm_decrypt(legacy, encrypted_value)
    if encrypted_value.startswith(b"v20"):
        # App-bound: wymaga klucza z Local State (działa przy uprawnieniach administratora)
        if not app_bound:
            return None
        return _aes_gcm_decrypt(app_bound, encrypted_value)
    return None

def _extract_from_firefox():
    pattern = os.path.expandvars(r"%APPDATA%\Mozilla\Firefox\Profiles\*\cookies.sqlite")
    for db_path in glob.glob(pattern):
        tmp = tempfile.mktemp(suffix=".sqlite")
        try:
            shutil.copyfile(db_path, tmp)
            con = sqlite3.connect(tmp)
            row = con.execute(
                "SELECT value FROM moz_cookies WHERE host LIKE ? AND name = ? ORDER BY lastAccessed DESC",
                ('%tipply%', 'auth_token')
            ).fetchone()
            con.close()
            if row and row[0]:
                return row[0].strip()
        except Exception:
            pass
        finally:
            if os.path.exists(tmp):
                try: os.remove(tmp)
                except Exception: pass
    return None

def _extract_from_chromium_browser(user_data_path):
    keys = _get_chromium_keys(os.path.join(user_data_path, "Local State"))
    if not keys[0] and not keys[1]:
        return None

    candidates = glob.glob(os.path.join(user_data_path, "*", "Network", "Cookies")) + \
                 glob.glob(os.path.join(user_data_path, "*", "Cookies"))

    for db_path in candidates:
        tmp = tempfile.mktemp(suffix=".sqlite")
        try:
            shutil.copyfile(db_path, tmp)
            con = sqlite3.connect(tmp)
            rows = con.execute(
                "SELECT encrypted_value FROM cookies WHERE host_key LIKE ? AND name = ? ORDER BY last_access_utc DESC",
                ('%tipply%', 'auth_token')
            ).fetchall()
            con.close()
            for (enc,) in rows:
                decrypted = _decrypt_chromium_cookie(keys, enc)
                if decrypted:
                    return decrypted.strip()
        except Exception:
            pass
        finally:
            if os.path.exists(tmp):
                try: os.remove(tmp)
                except Exception: pass
    return None

def find_tipply_auth_token_in_browsers():
    token = _extract_from_firefox()
    if token:
        return token

    for c_path in [
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data"),
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\User Data"),
        os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data"),
        os.path.expandvars(r"%APPDATA%\Opera Software\Opera Stable"),
        os.path.expandvars(r"%LOCALAPPDATA%\Vivaldi\User Data"),
    ]:
        if os.path.exists(c_path):
            token = _extract_from_chromium_browser(c_path)
            if token:
                return token
    return None

def _auth_headers(auth_token):
    return {
        "User-Agent": UA,
        "Accept": "application/json",
        "Referer": "https://app.tipply.pl/",
        "Cookie": f"auth_token={auth_token.strip()}"
    }

def verify_tipply_session(auth_token):
    if not auth_token:
        return False, "Brak tokenu autoryzacji"
    try:
        r = requests.get(f"{PROXY}/user", headers=_auth_headers(auth_token), timeout=6)
        if r.status_code == 200:
            return True, r.json()
        if r.status_code == 401:
            return False, "Sesja wygasła"
        return False, f"Błąd serwera Tipply: {r.status_code}"
    except Exception as e:
        return False, f"Błąd połączenia: {e}"

def get_tipply_user_profile(auth_token):
    if not auth_token:
        return None

    headers = _auth_headers(auth_token)
    profile_data = {}
    try:
        r_prof = requests.get(f"{PROXY}/user/profile", headers=headers, timeout=5)
        if r_prof.status_code == 200:
            prof = r_prof.json() or {}
            profile_data["google_avatar_url"] = prof.get("google_avatar_url")
            profile_data["avatar"] = prof.get("avatar")

        r_user = requests.get(f"{PROXY}/user", headers=headers, timeout=5)
        if r_user.status_code == 200:
            user = r_user.json() or {}
            profile_data["username"] = user.get("username")
            profile_data["id"] = user.get("id")
    except Exception:
        pass

    return profile_data if profile_data else None

import unicodedata

def _normalize_nick(nick):
    if not nick:
        return ""
    nfd = unicodedata.normalize('NFKD', str(nick).strip().lower())
    return "".join(c for c in nfd if not unicodedata.combining(c))

def fetch_real_email_from_tipply(auth_token, tip_id=None, payment_id=None, nickname=None,
                                 amount_pln=None, max_attempts=4):
    if not auth_token:
        return None

    headers = _auth_headers(auth_token)
    delays = [0, 0.7, 1.4, 2.2]
    target = _normalize_nick(nickname)
    ids = [str(x).strip() for x in (tip_id, payment_id) if x]

    for attempt in range(min(max_attempts, len(delays))):
        if delays[attempt]:
            time.sleep(delays[attempt])
        try:
            r = requests.get(f"{PROXY}/user/tips?limit=20", headers=headers, timeout=5)
            if r.status_code == 401:
                return None
            if r.status_code != 200:
                continue

            for t in r.json() or []:
                t_id = str(t.get("id", "")).strip()
                t_pid = str(t.get("payment_id", "")).strip()

                matched = any(i and (i == t_id or i == t_pid or i in t_id or i in t_pid) for i in ids)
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
        except Exception:
            pass
    return None
