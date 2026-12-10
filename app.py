import customtkinter as ctk
import threading
import queue
import requests
import logging
import json
import os
import platform
import pystray
import sys
import time
import re
import ctypes
import io
import webbrowser
from PIL import Image, ImageDraw, ImageOps

import tipply_auth

# ==========================================
# CZCIONKI I WYGLĄD (DM SANS & MODERN DARK)
# ==========================================
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

WIDGET_HOST = "https://widgets.tipply.pl"
EVENTS_HOST = "https://events.tipply.pl"
API_TICKET = "https://tipply.pl/api/widget/{wid}/stream-ticket"


def init_custom_fonts():
    candidates = [
        os.path.join(getattr(sys, '_MEIPASS', ''), "assets", "DMSans.ttf"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "DMSans.ttf"),
        "assets/DMSans.ttf"
    ]
    for path in candidates:
        if path and os.path.exists(path):
            try:
                ctypes.windll.gdi32.AddFontResourceExW(os.path.abspath(path), 0x10, 0)
                return "DM Sans"
            except Exception:
                pass
    return "Segoe UI"


FONT_NAME = init_custom_fonts()
APP_FONT = (FONT_NAME, 14.5)
APP_FONT_BOLD = (FONT_NAME, 14.5, "bold")
APP_FONT_HEADER = (FONT_NAME, 22, "bold")
APP_FONT_TITLE = (FONT_NAME, 16, "bold")
APP_FONT_SMALL = (FONT_NAME, 12.5)
APP_FONT_LOG = (FONT_NAME, 14)
APP_FONT_MONO = ("Consolas", 12)


def get_safe_config_path():
    if platform.system() == "Windows":
        base_dir = os.getenv('APPDATA', os.path.expanduser('~'))
    else:
        base_dir = os.getenv('XDG_CONFIG_HOME', os.path.expanduser('~/.config'))
    app_dir = os.path.join(base_dir, "TipplyBridgeBySZABLIX")
    os.makedirs(app_dir, exist_ok=True)
    return os.path.join(app_dir, "config.json")


CONFIG_FILE = get_safe_config_path()


def parse_widget_id(raw):
    """Wyciąga ID widgetu z linku widgets.tipply.pl/.../{TYPE}/{id}/{templateId} albo z samego ID."""
    if not raw:
        return ""
    raw = raw.strip()
    if "://" not in raw:
        return raw.split("?")[0].split("#")[0].strip().strip("/")

    path = raw.split("?")[0].split("#")[0]
    parts = [p for p in path.split("://", 1)[-1].split("/")[1:] if p]
    if len(parts) >= 2:
        return parts[1]
    return parts[0] if parts else ""


class QueueHandler(logging.Handler):
    def __init__(self, log_queue):
        super().__init__()
        self.log_queue = log_queue

    def emit(self, record):
        self.log_queue.put(self.format(record))


class TipplyBridgeApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Tipply Bridge by SZABLIX")

        try:
            if hasattr(sys, '_MEIPASS'):
                ikona_path = os.path.join(sys._MEIPASS, "logo.ico")
            else:
                ikona_path = "logo.ico"
            self.root.iconbitmap(ikona_path)
        except Exception:
            pass

        self.root.geometry("760x600")
        self.root.resizable(False, False)
        self.root.configure(fg_color="#12141a")
        self.root.protocol('WM_DELETE_WINDOW', self.on_closing)

        self.config = {
            "se_jwt": "",
            "se_channel_id": "",
            "tipply_widget_id": "",
            "tipply_user_id": "",
            "tipply_auth_token": "",
            "tipply_username": "",
            "auto_refresh": True
        }
        self.is_running = False
        self.stop_event = threading.Event()
        self.worker = None
        self._active_resp = None
        self.processed_tips = set()
        self.email_cache = {}
        self.tray_icon = None
        self.avatar_img = None
        self.github_icon = self.load_github_icon()

        self.log_queue = queue.Queue()
        self.logger = logging.getLogger("TipplyBridge")
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)

        logging.getLogger('urllib3').setLevel(logging.ERROR)

        queue_handler = QueueHandler(self.log_queue)
        queue_handler.setFormatter(logging.Formatter('%(asctime)s | %(message)s', datefmt='%H:%M:%S'))
        self.logger.addHandler(queue_handler)

        self.session = tipply_auth.TipplySession(
            state_cb=self._session_state,
            token_cb=self._session_token,
            allow_cdp=True
        )

        self.build_wizard_screen()
        self.build_main_screen()
        self.build_settings_screen()

        if self.load_config():
            self.update_user_profile_display()
            self.show_main()
        else:
            self.show_wizard()

        self.root.after(100, self.poll_log_queue)

    # --- SESJA ---
    def _session_state(self, kind, text):
        self.logger.info(text)

    def _session_token(self, token, source):
        if token and self.config.get("tipply_auth_token") != token:
            self.config["tipply_auth_token"] = token
            self.save_config()

    def refresh_session_now(self, allow_cdp=True, status_cb=None):
        def work():
            ok, msg, source = self.session.refresh(force=True, allow_cdp=allow_cdp)
            if status_cb:
                self.root.after(0, lambda: status_cb(ok, msg))
            if ok:
                self.root.after(0, lambda: self.adopt_token(self.session.token, source or "przeglądarka"))
        threading.Thread(target=work, daemon=True).start()

    def render_diag(self, textbox):
        """Uruchamia diagnostykę źródeł i wypisuje wynik do podanego pola."""
        def work():
            rows = self.session.diagnose(allow_cdp=True)
            lines = []
            marks = {"ok": "✅", "warn": "⚠️", "fail": "❌", "skip": "⏭"}
            for row in rows:
                lines.append(f"{marks.get(row['state'], '•')} {row['source']}: {row['detail']}")
            lines.append("")
            lines.append(f"Transport: {tipply_auth.transport_name()}")
            lines.append(f"Przeglądarki: {', '.join(tipply_auth.browser_running()) or 'brak'}")
            self.root.after(0, lambda: self._set_diag(textbox, "\n".join(lines)))
        threading.Thread(target=work, daemon=True).start()

    def _set_diag(self, textbox, text):
        if textbox is None:
            return
        textbox.configure(state="normal")
        textbox.delete("1.0", "end")
        textbox.insert("1.0", text)
        textbox.configure(state="disabled")

    # --- SIEC ---
    def widget_headers(self, with_auth=True):
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": WIDGET_HOST,
            "Referer": WIDGET_HOST + "/",
        }
        token = self.config.get("tipply_auth_token")
        if with_auth and token:
            headers["Cookie"] = f"auth_token={token.strip()}"
        return headers

    def request_ticket(self, widget_id, timeout=10):
        r = requests.post(API_TICKET.format(wid=widget_id), headers=self.widget_headers(), timeout=timeout)
        if r.status_code != 200:
            return None
        try:
            return (r.json() or {}).get("ticket")
        except Exception:
            return None

    def load_github_icon(self):
        candidates = [
            os.path.join(getattr(sys, '_MEIPASS', ''), "assets", "github.png"),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "github.png"),
            "assets/github.png"
        ]
        for p in candidates:
            if p and os.path.exists(p):
                try:
                    return ctk.CTkImage(Image.open(p), size=(16, 16))
                except Exception:
                    pass
        return None

    def open_github_repo(self):
        try:
            webbrowser.open_new_tab("https://github.com/KrolestwoSZABLIXa/tipply-bridge")
        except Exception:
            pass

    def download_and_crop_avatar(self, username="Gość", avatar_url=None, size=(38, 38)):
        cache_path = os.path.join(os.path.dirname(CONFIG_FILE), "avatar.png")
        if avatar_url:
            try:
                headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
                r = requests.get(avatar_url, headers=headers, timeout=5)
                if r.status_code == 200:
                    raw_img = Image.open(io.BytesIO(r.content)).convert("RGBA")
                    scale = 4
                    mask = Image.new('L', (size[0] * scale, size[1] * scale), 0)
                    draw = ImageDraw.Draw(mask)
                    draw.ellipse((0, 0, mask.size[0] - 1, mask.size[1] - 1), fill=255)
                    fitted = ImageOps.fit(raw_img, mask.size, centering=(0.5, 0.5))
                    fitted.putalpha(mask)
                    output = fitted.resize(size, Image.Resampling.LANCZOS)
                    output.save(cache_path)
                    return output
            except Exception:
                pass

        if os.path.exists(cache_path) and username != "Gość":
            try:
                return Image.open(cache_path)
            except Exception:
                pass

        scale = 4
        img = Image.new("RGBA", (size[0] * scale, size[1] * scale), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        bg_color = (99, 102, 241) if username and username != "Gość" else (51, 65, 85)
        draw.ellipse((0, 0, img.size[0] - 1, img.size[1] - 1), fill=bg_color)
        initial = (username[0].upper() if username else "G")
        draw.text((img.size[0] // 2, img.size[1] // 2), initial, fill=(255, 255, 255), anchor="mm")
        return img.resize(size, Image.Resampling.LANCZOS)

    def get_avatar_image(self, username="Gość", avatar_url=None, size=(38, 38)):
        return ctk.CTkImage(self.download_and_crop_avatar(username, avatar_url, size), size=size)

    def on_closing(self):
        if self.is_running:
            self.logger.info("Aplikacja działa w tle...")
            self.hide_window()
        else:
            self.quit_app_entirely()

    def quit_app_entirely(self):
        self.is_running = False
        self.stop_event.set()
        self._close_active_resp()
        try:
            self.session.stop()
        except Exception:
            pass
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        self.root.destroy()
        os._exit(0)

    # --- SESJA ---
    def adopt_token(self, token, source):
        if not token:
            return
        self.config["tipply_auth_token"] = token
        self.logger.info(f"📧 Sesja Tipply z: {source}")

        prof = tipply_auth.get_tipply_user_profile(token) or {}
        if prof.get("username"):
            self.config["tipply_username"] = prof["username"]
        if prof.get("id"):
            self.config["tipply_user_id"] = str(prof["id"])
        if prof.get("username") or prof.get("google_avatar_url"):
            self.get_avatar_image(prof.get("username", "Gość"), prof.get("google_avatar_url"))

        self.save_config()
        self.update_user_profile_display()

    def run_session_scan(self, allow_cdp, status_cb, done_cb, diag_box=None):
        """Skanuje ciasteczka i clearance, opcjonalnie przez CDP. Woła done_cb(ok, komunikat)."""
        def work():
            if diag_box is not None:
                self.render_diag(diag_box)

            if allow_cdp and tipply_auth.browser_running() and not tipply_auth.cdp_available():
                status_cb("Przełączam przeglądarkę w tryb DevTools…", "#f59e0b")
                started = tipply_auth.relaunch_with_cdp()
                if not started:
                    status_cb("Nie udało się otworzyć portu debugowania — zamknij przeglądarkę ręcznie.",
                              "#f59e0b")

            ok, msg, source = self.session.refresh(force=True, allow_cdp=allow_cdp)

            if ok:
                token = self.session.token
                self.root.after(0, lambda: self.adopt_token(token, source or "przeglądarka"))
                done_cb(True, f"✅ Sesja aktywna ({source}) — e-maile będą prawdziwe.")
            else:
                done_cb(False, msg)
        threading.Thread(target=work, daemon=True).start()

    # --- KONFIGURACJA ---
    def load_config(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)

                legacy = data.pop("tipply_token", "")
                if legacy and not data.get("tipply_widget_id"):
                    data["tipply_widget_id"] = parse_widget_id(legacy)

                self.config.update({k: v for k, v in data.items() if k in self.config})
                if self.config.get("tipply_auth_token"):
                    self.session.adopt(self.config["tipply_auth_token"], "konfiguracja")
                if (self.config.get("se_jwt") and
                        self.config.get("se_channel_id") and
                        self.config.get("tipply_widget_id")):
                    return True
            except Exception as e:
                self.logger.warning(f"Błąd odczytu konfiguracji: {e}")
        return False

    def save_config(self):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=2)
        except Exception as e:
            self.logger.error(f"Błąd zapisu konfiguracji: {e}")

    def extract_tipply_token(self, raw_input):
        return parse_widget_id(raw_input)

    # --- KREATOR I EKRANY ---
    def build_wizard_screen(self):
        self.wizard_frame = ctk.CTkFrame(self.root, fg_color="#12141a")
        self.wizard_step = 0
        self.wizard_auto_var = ctk.BooleanVar(value=bool(self.config.get("auto_refresh", True)))

        self.wizard_title = ctk.CTkLabel(self.wizard_frame, text="Witaj w Tipply Bridge!", font=APP_FONT_HEADER, text_color="#f8fafc")
        self.wizard_title.pack(pady=(22, 10))

        self.wizard_desc = ctk.CTkLabel(self.wizard_frame, text="", font=APP_FONT, justify="center", wraplength=580, text_color="#94a3b8")
        self.wizard_desc.pack(fill="x", padx=40, pady=(0, 12))

        self.wizard_content_frame = ctk.CTkFrame(self.wizard_frame, fg_color="transparent")
        self.wizard_content_frame.pack(fill="both", expand=True, padx=40)

        self.wizard_entry = ctk.CTkEntry(
            self.wizard_content_frame, width=520, height=42, font=APP_FONT,
            fg_color="#1a1d24", border_color="#2b303c", border_width=1
        )

        self.wizard_scan_btn = ctk.CTkButton(
            self.wizard_content_frame, text="🔎 Skanuj ciasteczka przeglądarek",
            font=APP_FONT_BOLD, height=38, width=520,
            fg_color="#10b981", hover_color="#059669",
            command=lambda: self.wizard_session(False)
        )
        self.wizard_cdp_btn = ctk.CTkButton(
            self.wizard_content_frame, text="🌐 Tryb DevTools (restart przeglądarki)",
            font=APP_FONT_BOLD, height=38, width=520,
            fg_color="#334155", hover_color="#475569",
            command=lambda: self.wizard_session(True)
        )
        self.wizard_auto_status = ctk.CTkLabel(
            self.wizard_content_frame, text="", font=APP_FONT_SMALL, wraplength=520
        )
        self.wizard_auth_entry = ctk.CTkEntry(
            self.wizard_content_frame, width=520, height=36, font=APP_FONT_SMALL,
            fg_color="#1a1d24", border_color="#2b303c", border_width=1,
            placeholder_text="…albo wklej auth_token ręcznie (opcjonalnie)"
        )
        self.wizard_auto_toggle = ctk.CTkCheckBox(
            self.wizard_content_frame,
            text="Automatyczne odświeżanie sesji i Cloudflare w tle",
            font=APP_FONT_SMALL, variable=self.wizard_auto_var,
            checkbox_width=18, checkbox_height=18, border_width=2,
            fg_color="#3b82f6", hover_color="#2563eb",
            command=self._save_auto_refresh
        )
        self.wizard_diag = ctk.CTkTextbox(
            self.wizard_content_frame, height=86, width=520, font=APP_FONT_MONO,
            fg_color="#0f1116", border_width=1, border_color="#242833", corner_radius=10,
            state="disabled", wrap="word"
        )
        self.wizard_divider_label = ctk.CTkLabel(
            self.wizard_content_frame, text="── LINK DO WIDŻETU ALERTÓW (WYMAGANY) ──",
            font=APP_FONT_SMALL, text_color="#64748b"
        )
        self.wizard_widget_btn = ctk.CTkButton(
            self.wizard_content_frame, text="🔗 Sprawdź link i zapisz",
            font=APP_FONT_BOLD, height=38, width=230,
            fg_color="#3b82f6", hover_color="#2563eb",
            command=self.confirm_use_widget_link
        )

        btn_frame = ctk.CTkFrame(self.wizard_frame, fg_color="transparent")
        btn_frame.pack(fill="x", side="bottom", pady=20, padx=40)

        self.btn_wiz_back = ctk.CTkButton(
            btn_frame, text="← Wstecz", font=APP_FONT, command=self.wizard_go_back,
            state="disabled", width=120, fg_color="#1e222a", hover_color="#2b313d"
        )
        self.btn_wiz_back.pack(side="left")

        self.btn_wiz_next = ctk.CTkButton(
            btn_frame, text="Dalej →", font=APP_FONT_BOLD, command=self.wizard_go_next, width=150,
            fg_color="#3b82f6", hover_color="#2563eb"
        )
        self.btn_wiz_next.pack(side="right")

    def show_wizard(self):
        self.hide_all_frames()
        self.wizard_frame.pack(fill="both", expand=True)
        self.update_wizard_ui()

    def update_wizard_ui(self):
        for child in self.wizard_content_frame.winfo_children():
            child.pack_forget()

        if self.wizard_step == 0:
            self.wizard_title.configure(text="Krok 1/3: StreamElements JWT Token")
            self.wizard_desc.configure(
                text="Zaloguj się na streamelements.com, kliknij profilowe w prawym górnym rogu -> My account -> Channels.\n\nSkopiuj 'JWT Token' i wklej go poniżej:"
            )
            self.wizard_entry.delete(0, 'end')
            self.wizard_entry.insert(0, self.config.get("se_jwt", ""))
            self.wizard_entry.pack(pady=18)
            self.btn_wiz_back.configure(state="disabled")
            self.btn_wiz_next.configure(text="Dalej →")

        elif self.wizard_step == 1:
            self.wizard_title.configure(text="Krok 2/3: StreamElements Account ID")
            self.wizard_desc.configure(
                text="W tym samym miejscu (profilowe -> My account -> Channels na StreamElements) skopiuj swój 'Account ID':"
            )
            self.wizard_entry.delete(0, 'end')
            self.wizard_entry.insert(0, self.config.get("se_channel_id", ""))
            self.wizard_entry.pack(pady=18)
            self.btn_wiz_back.configure(state="normal")
            self.btn_wiz_next.configure(text="Dalej →")

        elif self.wizard_step == 2:
            self.wizard_title.configure(text="Krok 3/3: Połącz z Tipply")
            self.wizard_desc.configure(
                text="Sesja daje prawdziwe e-maile widzów w StreamElements. Zaloguj się najpierw na tipply.pl w przeglądarce.\n\n"
                     "Potem wklej link do widżetu alertów (TIP_ALERT) z konfiguratora Tipply."
            )
            self.wizard_scan_btn.pack(pady=(2, 4))
            self.wizard_cdp_btn.pack(pady=(0, 4))
            self.wizard_auto_status.pack(pady=(0, 6))
            self.wizard_auth_entry.delete(0, 'end')
            self.wizard_auth_entry.insert(0, self.config.get("tipply_auth_token", ""))
            self.wizard_auth_entry.pack(pady=(0, 6))

            self.wizard_auto_toggle.pack(pady=(0, 8))
            self.wizard_diag.pack(pady=(0, 8))
            self.render_diag(self.wizard_diag)

            self.wizard_divider_label.pack(pady=(2, 4))
            self.wizard_entry.delete(0, 'end')
            self.wizard_entry.insert(0, self.config.get("tipply_widget_id", ""))
            self.wizard_entry.pack(pady=(0, 6))

            self.wizard_widget_btn.pack(pady=(0, 6))

            self.btn_wiz_back.configure(state="normal")
            self.btn_wiz_next.configure(text="Zakończ konfigurację")

        elif self.wizard_step == 3:
            self.wizard_title.configure(text="Wszystko gotowe! 🎉")
            self.wizard_desc.configure(
                text="Aplikacja została pomyślnie skonfigurowana.\n\nMostek przekazuje wpłaty w czasie rzeczywistym z zachowaniem pełnego bezpieczeństwa na streamie (Stream-Safe)."
            )
            self.btn_wiz_back.configure(state="normal")
            self.btn_wiz_next.configure(text="ZACZYNAMY! 🚀")

    def _save_auto_refresh(self):
        self.config["auto_refresh"] = bool(self.wizard_auto_var.get())
        self.save_config()

    def wizard_session(self, allow_cdp):
        self.wizard_auto_status.configure(text="⏳ Szukam sesji Tipply...", text_color="#f1c40f")
        self.run_session_scan(
            allow_cdp,
            lambda txt, color: self.wizard_auto_status.configure(text=txt, text_color=color),
            lambda ok, txt: self.wizard_auto_status.configure(
                text=txt, text_color="#10b981" if ok else "#f59e0b"
            ),
            diag_box=self.wizard_diag,
        )

    def confirm_use_widget_link(self):
        val = self.wizard_entry.get().strip()
        wid = parse_widget_id(val)
        if not wid:
            self.wizard_auto_status.configure(
                text="❌ Wklej link do widżetu alertów (TIP_ALERT).", text_color="#ef4444"
            )
            return

        self.wizard_auto_status.configure(text="⏳ Sprawdzam link widgetu...", text_color="#f1c40f")
        self.root.update_idletasks()

        try:
            ticket = self.request_ticket(wid)
        except Exception:
            ticket = None

        if not ticket:
            self.wizard_auto_status.configure(
                text="❌ Link nie działa. Skopiuj świeży link z konfiguratora Tipply (linki rotują).",
                text_color="#ef4444"
            )
            return

        self.config["tipply_widget_id"] = wid
        if not self.config.get("tipply_username"):
            self.config["tipply_username"] = "Gość"
        self.wizard_auto_status.configure(text="✅ Link działa i został zapisany.", text_color="#10b981")
        self.wizard_step = 3
        self.update_wizard_ui()

    def wizard_go_next(self):
        val = self.wizard_entry.get().strip()
        if self.wizard_step == 0:
            if not val:
                return
            self.config["se_jwt"] = val.replace("Bearer", "").strip()
        elif self.wizard_step == 1:
            if not val:
                return
            self.config["se_channel_id"] = val
        elif self.wizard_step == 2:
            if not self.config.get("tipply_widget_id"):
                if val:
                    self.confirm_use_widget_link()
                    return
                self.wizard_auto_status.configure(
                    text="❌ Link do widżetu jest wymagany.", text_color="#ef4444"
                )
                return

        if self.wizard_step < 3:
            self.wizard_step += 1
            self.update_wizard_ui()
        else:
            manual = self.wizard_auth_entry.get().strip()
            if manual and manual != self.config.get("tipply_auth_token"):
                if self.session.adopt(manual, "ręcznie"):
                    self.adopt_token(manual, "ręcznie")
                else:
                    self.config["tipply_auth_token"] = manual
                    self.logger.warning("⚠️ auth_token nieaktywny — tryb adresów zastępczych.")
            self.save_config()
            self.update_user_profile_display()
            self.show_main()

    def wizard_go_back(self):
        if self.wizard_step > 0:
            self.wizard_step -= 1
            self.update_wizard_ui()

    # --- EKRAN GŁÓWNY ---
    def build_main_screen(self):
        self.main_frame = ctk.CTkFrame(self.root, fg_color="#12141a")

        header_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        header_frame.pack(fill="x", padx=25, pady=(18, 14))

        title_box = ctk.CTkFrame(header_frame, fg_color="transparent")
        title_box.pack(side="left")

        ctk.CTkLabel(
            title_box, text="Tipply Bridge",
            font=ctk.CTkFont(family=FONT_NAME, size=21, weight="bold"), text_color="#f8fafc"
        ).pack(side="left")

        ctk.CTkLabel(
            title_box, text="by SZABLIX",
            font=ctk.CTkFont(family=FONT_NAME, size=15, weight="bold"), text_color="#94a3b8"
        ).pack(side="left", padx=(7, 0), pady=(4, 0))

        top_right_box = ctk.CTkFrame(header_frame, fg_color="transparent")
        top_right_box.pack(side="right")

        ctk.CTkLabel(
            top_right_box, text="v1.5",
            font=(FONT_NAME, 13, "bold"), text_color="#94a3b8",
            fg_color="#1a1d24", corner_radius=8, width=50, height=28
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            top_right_box,
            text=" GitHub" if self.github_icon else "GitHub ↗",
            image=self.github_icon, compound="left",
            font=(FONT_NAME, 13, "bold"), text_color="#e2e8f0",
            fg_color="#1a1d24", hover_color="#282d38",
            corner_radius=8, height=28, width=88, cursor="hand2",
            command=self.open_github_repo
        ).pack(side="left")

        content_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        content_frame.pack(fill="both", expand=True, padx=25, pady=(0, 22))

        self.left_card = ctk.CTkFrame(
            content_frame, width=250, corner_radius=18,
            fg_color="#1a1d24", border_width=1, border_color="#2a2e39"
        )
        self.left_card.pack(side="left", fill="y", padx=(0, 18))
        self.left_card.pack_propagate(False)

        self.btn_toggle = ctk.CTkButton(
            self.left_card, text="⏻ START",
            font=(FONT_NAME, 20, "bold"),
            fg_color="#10b981", hover_color="#059669",
            corner_radius=14, height=76, width=210,
            command=self.toggle_connection
        )
        self.btn_toggle.pack(pady=(45, 16), padx=20)

        self.status_box = ctk.CTkFrame(self.left_card, fg_color="transparent")
        self.status_box.pack(pady=(0, 20))

        self.lbl_status = ctk.CTkLabel(
            self.status_box, text="🔴 Rozłączono", font=APP_FONT_BOLD, text_color="#f87171"
        )
        self.lbl_status.pack()

        profile_container = ctk.CTkFrame(
            self.left_card, fg_color="#13151b", corner_radius=12,
            border_width=1, border_color="#242833", height=60
        )
        profile_container.pack(side="bottom", fill="x", padx=12, pady=12)
        profile_container.pack_propagate(False)

        self.avatar_img = self.get_avatar_image("Gość")
        self.lbl_avatar = ctk.CTkLabel(profile_container, text="", image=self.avatar_img)
        self.lbl_avatar.pack(side="left", padx=(10, 8))

        user_text_frame = ctk.CTkFrame(profile_container, fg_color="transparent")
        user_text_frame.pack(side="left", fill="y", pady=8)

        self.lbl_username = ctk.CTkLabel(
            user_text_frame, text="Gość", font=(FONT_NAME, 12, "bold"),
            text_color="#f1f5f9", anchor="w"
        )
        self.lbl_username.pack(anchor="w")

        self.lbl_user_sub = ctk.CTkLabel(
            user_text_frame, text="Tryb widgetu", font=(FONT_NAME, 10),
            text_color="#64748b", anchor="w"
        )
        self.lbl_user_sub.pack(anchor="w")

        self.btn_settings = ctk.CTkButton(
            profile_container, text="⚙", font=(FONT_NAME, 16),
            width=34, height=34, corner_radius=8,
            fg_color="#1e222b", hover_color="#2d3340", text_color="#cbd5e1",
            command=self.show_settings
        )
        self.btn_settings.pack(side="right", padx=(0, 8))

        self.right_card = ctk.CTkFrame(
            content_frame, corner_radius=18,
            fg_color="#1a1d24", border_width=1, border_color="#2a2e39"
        )
        self.right_card.pack(side="right", fill="both", expand=True)

        ctk.CTkLabel(
            self.right_card, text="Dziennik zdarzeń", font=APP_FONT_TITLE, text_color="#cbd5e1"
        ).pack(pady=(16, 10))

        self.log_text = ctk.CTkTextbox(
            self.right_card, state="disabled", fg_color="#12141a",
            border_width=1, border_color="#232732", corner_radius=14,
            font=APP_FONT_LOG, wrap="word"
        )
        self.log_text.pack(fill="both", expand=True, padx=16, pady=(0, 16))

        self.log_text.tag_config("time", foreground="#64748b")
        self.log_text.tag_config("sep", foreground="#334155")
        self.log_text.tag_config("normal", foreground="#e2e8f0")
        self.log_text.tag_config("tip", foreground="#10b981")
        self.log_text.tag_config("success", foreground="#34d399")
        self.log_text.tag_config("warn", foreground="#fbbf24")
        self.log_text.tag_config("error", foreground="#f87171")
        self.log_text.tag_config("info", foreground="#38bdf8")
        self.log_text.tag_config("muted", foreground="#94a3b8")
        self.log_text.tag_config("new_line", background="#1e293b")

    def update_user_profile_display(self):
        username = self.config.get("tipply_username")
        auth_token = self.config.get("tipply_auth_token")

        cache_path = os.path.join(os.path.dirname(CONFIG_FILE), "avatar.png")
        if os.path.exists(cache_path) and username and username != "Gość":
            try:
                cached = Image.open(cache_path)
                self.avatar_img = ctk.CTkImage(cached, size=(38, 38))
                self.lbl_avatar.configure(image=self.avatar_img)
            except Exception:
                pass

        def fetch_bg():
            prof = self.session.profile() if auth_token else None
            if prof and isinstance(prof, dict):
                name = prof.get("username", username or "Konto Tipply")
                self.config["tipply_username"] = name
                pil_img = self.download_and_crop_avatar(name, prof.get("google_avatar_url"))
                self.root.after(0, lambda: self._apply_profile_ui(name, True, pil_img))
            else:
                pil_img = self.download_and_crop_avatar(username or "Gość")
                self.root.after(0, lambda: self._apply_profile_ui(username or "Gość", bool(auth_token), pil_img))

        if auth_token:
            threading.Thread(target=fetch_bg, daemon=True).start()
        else:
            self._apply_profile_ui(username or "Gość", False, self.download_and_crop_avatar("Gość"))

    def _apply_profile_ui(self, name, has_auth, pil_img=None):
        self.lbl_username.configure(text=name)
        self.lbl_user_sub.configure(text="Tipply połączone" if has_auth else "Tryb widgetu")
        if pil_img:
            self.avatar_img = ctk.CTkImage(pil_img, size=(38, 38))
            self.lbl_avatar.configure(image=self.avatar_img)

    # --- EKRAN USTAWIEŃ ---
    def build_settings_screen(self):
        self.settings_frame = ctk.CTkFrame(self.root, fg_color="#12141a")
        self.settings_auto_var = ctk.BooleanVar(value=bool(self.config.get("auto_refresh", True)))

        top_bar = ctk.CTkFrame(self.settings_frame, fg_color="transparent")
        top_bar.pack(fill="x", padx=25, pady=(15, 10))

        ctk.CTkButton(
            top_bar, text="← Wróć", font=APP_FONT, width=100, height=36,
            fg_color="#1e222a", hover_color="#2b313d", command=self.show_main
        ).pack(side="left")

        ctk.CTkLabel(
            top_bar, text="Ustawienia połączenia", font=APP_FONT_TITLE, text_color="#f8fafc"
        ).pack(side="left", padx=20)

        form_frame = ctk.CTkFrame(
            self.settings_frame, corner_radius=18,
            fg_color="#1a1d24", border_width=1, border_color="#2a2e39"
        )
        form_frame.pack(fill="both", expand=True, padx=25, pady=(0, 20))

        ctk.CTkLabel(form_frame, text="StreamElements JWT Token:", font=APP_FONT_BOLD).pack(anchor="w", padx=25, pady=(12, 2))
        self.entry_jwt = ctk.CTkEntry(form_frame, width=600, font=APP_FONT, fg_color="#12141a", border_color="#242833")
        self.entry_jwt.pack(padx=25)

        ctk.CTkLabel(form_frame, text="StreamElements Account ID:", font=APP_FONT_BOLD).pack(anchor="w", padx=25, pady=(8, 2))
        self.entry_channel = ctk.CTkEntry(form_frame, width=600, font=APP_FONT, fg_color="#12141a", border_color="#242833")
        self.entry_channel.pack(padx=25)

        ctk.CTkLabel(form_frame, text="Link do widżetu alertów Tipply:", font=APP_FONT_BOLD).pack(anchor="w", padx=25, pady=(8, 2))
        self.entry_tipply = ctk.CTkEntry(form_frame, width=600, font=APP_FONT, fg_color="#12141a", border_color="#242833")
        self.entry_tipply.pack(padx=25)

        ctk.CTkLabel(form_frame, text="Tipply auth_token (do prawdziwych e-maili):", font=APP_FONT_BOLD).pack(anchor="w", padx=25, pady=(10, 2))

        auth_btns = ctk.CTkFrame(form_frame, fg_color="transparent")
        auth_btns.pack(fill="x", padx=25, pady=(0, 4))
        ctk.CTkButton(
            auth_btns, text="🔎 Skanuj ciasteczka", font=APP_FONT_SMALL, width=150, height=30,
            fg_color="#10b981", hover_color="#059669",
            command=lambda: self.settings_session(False)
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            auth_btns, text="🌐 Tryb DevTools", font=APP_FONT_SMALL, width=150, height=30,
            fg_color="#334155", hover_color="#475569",
            command=lambda: self.settings_session(True)
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            auth_btns, text="♻ Odśwież sesję", font=APP_FONT_SMALL, width=140, height=30,
            fg_color="#3b82f6", hover_color="#2563eb",
            command=self.settings_refresh_now
        ).pack(side="left")

        self.entry_tipply_auth = ctk.CTkEntry(form_frame, width=600, font=APP_FONT, fg_color="#12141a", border_color="#242833")
        self.entry_tipply_auth.pack(padx=25)

        self.lbl_settings_status = ctk.CTkLabel(form_frame, text="", font=APP_FONT_SMALL, wraplength=600)
        self.lbl_settings_status.pack(anchor="w", padx=25, pady=(2, 0))

        self.settings_diag = ctk.CTkTextbox(
            form_frame, height=96, width=600, font=APP_FONT_MONO,
            fg_color="#0f1116", border_width=1, border_color="#242833", corner_radius=10,
            state="disabled", wrap="word"
        )
        self.settings_diag.pack(padx=25, pady=(6, 0))

        self.settings_auto_toggle = ctk.CTkCheckBox(
            form_frame,
            text="Automatyczne odświeżanie sesji i Cloudflare w tle",
            font=APP_FONT_SMALL, variable=self.settings_auto_var,
            checkbox_width=18, checkbox_height=18, border_width=2,
            fg_color="#3b82f6", hover_color="#2563eb"
        )
        self.settings_auto_toggle.pack(anchor="w", padx=25, pady=(6, 0))

        ctk.CTkButton(
            form_frame, text="ZAPISZ ZMIANY", font=APP_FONT_BOLD,
            height=42, width=200, fg_color="#3b82f6", hover_color="#2563eb",
            command=self.save_settings
        ).pack(pady=(14, 10))

    def settings_session(self, allow_cdp):
        self.lbl_settings_status.configure(text="⏳ Szukam sesji Tipply...", text_color="#f1c40f")

        def done(ok, txt):
            self.lbl_settings_status.configure(text=txt, text_color="#10b981" if ok else "#f59e0b")
            if ok:
                self.entry_tipply_auth.delete(0, 'end')
                self.entry_tipply_auth.insert(0, self.config.get("tipply_auth_token", ""))

        self.run_session_scan(
            allow_cdp,
            lambda txt, color: self.lbl_settings_status.configure(text=txt, text_color=color),
            done,
            diag_box=self.settings_diag,
        )

    def settings_refresh_now(self):
        self.lbl_settings_status.configure(text="⏳ Odświeżam sesję i clearance...", text_color="#f1c40f")

        def done(ok, txt):
            self.lbl_settings_status.configure(text=txt, text_color="#10b981" if ok else "#f59e0b")
            if ok:
                self.entry_tipply_auth.delete(0, 'end')
                self.entry_tipply_auth.insert(0, self.config.get("tipply_auth_token", ""))

        self.refresh_session_now(allow_cdp=True, status_cb=done)

    def hide_all_frames(self):
        for f in [self.main_frame, self.settings_frame, self.wizard_frame]:
            f.pack_forget()

    def show_main(self):
        self.hide_all_frames()
        self.update_user_profile_display()
        self.main_frame.pack(fill="both", expand=True)

    def show_settings(self):
        if self.is_running:
            return
        self.entry_jwt.delete(0, 'end'); self.entry_jwt.insert(0, self.config.get("se_jwt", ""))
        self.entry_channel.delete(0, 'end'); self.entry_channel.insert(0, self.config.get("se_channel_id", ""))
        self.entry_tipply.delete(0, 'end'); self.entry_tipply.insert(0, self.config.get("tipply_widget_id", ""))
        self.entry_tipply_auth.delete(0, 'end'); self.entry_tipply_auth.insert(0, self.config.get("tipply_auth_token", ""))
        self.settings_auto_var.set(bool(self.config.get("auto_refresh", True)))
        self.lbl_settings_status.configure(text="")
        self.hide_all_frames()
        self.settings_frame.pack(fill="both", expand=True)
        self.render_diag(self.settings_diag)

    def save_settings(self):
        self.config["se_jwt"] = self.entry_jwt.get().replace("Bearer", "").strip()
        self.config["se_channel_id"] = self.entry_channel.get().strip()
        self.config["tipply_widget_id"] = parse_widget_id(self.entry_tipply.get())
        self.config["tipply_auth_token"] = self.entry_tipply_auth.get().strip()
        self.config["auto_refresh"] = bool(self.settings_auto_var.get())
        if self.config["tipply_auth_token"]:
            self.session.adopt(self.config["tipply_auth_token"], "ustawienia")
        self.save_config()
        self.update_user_profile_display()
        self.show_main()

    # --- DZIENNIK ZDARZEŃ ---
    def poll_log_queue(self):
        while not self.log_queue.empty():
            self._insert_log_line(self.log_queue.get())
        self.root.after(100, self.poll_log_queue)

    def _insert_log_line(self, line):
        self.log_text.configure(state="normal")
        start_index = self.log_text.index("end-1c")

        if " | " in line:
            time_part, content_part = line.split(" | ", 1)
            self.log_text.insert("end", time_part + " ", "time")
            self.log_text.insert("end", "│ ", "sep")

            tag = "normal"
            if "DONEJT" in content_part:
                tag = "tip"
            elif "✅" in content_part:
                tag = "success"
            elif "⚠️" in content_part:
                tag = "warn"
            elif "🔥" in content_part or "❌" in content_part:
                tag = "error"
            elif "🌐" in content_part or "📧" in content_part:
                tag = "info"
            elif "⏹" in content_part:
                tag = "muted"

            self.log_text.insert("end", content_part + "\n", tag)
        else:
            self.log_text.insert("end", line + "\n", "normal")

        end_index = self.log_text.index("end-1c")
        self.log_text.tag_add("new_line", start_index, end_index)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        self.root.after(350, lambda: self.log_text.tag_remove("new_line", "1.0", "end"))

    def update_status(self, connected):
        self.root.after(0, lambda: self._apply_status_ui(connected))

    def _apply_status_ui(self, connected):
        if connected:
            self.lbl_status.configure(text="🟢 Połączono", text_color="#10b981")
            self.btn_toggle.configure(text="⏼ STOP", fg_color="#ef4444", hover_color="#dc2626")
            self.is_running = True
        else:
            self.lbl_status.configure(text="🔴 Rozłączono", text_color="#f87171")
            self.btn_toggle.configure(text="⏻ START", fg_color="#10b981", hover_color="#059669")
            self.is_running = False
            self.stop_event.clear()

    def _close_active_resp(self):
        resp = self._active_resp
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
            self._active_resp = None

    def toggle_connection(self):
        if not self.is_running:
            self.logger.info("Uruchamianie mostu...")
            self.is_running = True
            self.stop_event.clear()
            self.worker = threading.Thread(target=self.run_bridge, daemon=True)
            self.worker.start()
        else:
            self.logger.info("Zatrzymywanie mostka...")
            self.is_running = False
            self.stop_event.set()
            self._close_active_resp()
            self.session.stop()
            self.update_status(False)

    # --- CACHE E-MAILI ---
    def prefetch_emails(self):
        if not self.session.token:
            return
        found = self.session.prefetch_recent_emails()
        if found:
            self.email_cache.update(found)
            self.logger.info(f"📧 W pamięci {len(self.email_cache)} adresów z historii wpłat")

    def email_refresher(self):
        while self.is_running and not self.stop_event.is_set():
            self.prefetch_emails()
            if self.stop_event.wait(180):
                break

    def run_bridge(self):
        candidates = [c for c in (self.config.get("tipply_widget_id"), self.config.get("tipply_user_id")) if c]
        if not candidates:
            self.logger.error("❌ Brak linku/ID widgetu Tipply.")
            self.update_status(False)
            return

        if self.config.get("auto_refresh", True):
            self.session._allow_cdp = True

        token = self.config.get("tipply_auth_token")
        if token:
            self.session.adopt(token, "start")
            ok, msg, src = self.session.refresh(force=True)
            if ok:
                self.logger.info(f"📧 Sesja aktywna ({src}) — e-maile widzów będą prawdziwe")
                if self.session.cf_ready:
                    self.logger.info("🌐 Cloudflare clearance gotowy")
                self.prefetch_emails()
                if self.config.get("auto_refresh", True):
                    self.session.start_keepalive()
                threading.Thread(target=self.email_refresher, daemon=True).start()
            else:
                self.logger.warning(f"⚠️ {msg} — e-maile zastępcze.")
        else:
            self.logger.warning("⚠️ Brak sesji — e-maile zastępcze. Dodaj auth_token w ustawieniach.")

        self.update_status(True)
        backoff = 1

        while self.is_running and not self.stop_event.is_set():
            ticket = None
            last_err = ""

            for cid in candidates:
                try:
                    ticket = self.request_ticket(cid)
                except Exception as e:
                    last_err = str(e)
                    ticket = None
                if ticket:
                    break

            if not ticket:
                self.logger.warning(f"⚠️ Nie udało się pobrać biletu Tipply ({last_err or 'HTTP/404'}).")
                if self.stop_event.wait(backoff):
                    break
                backoff = min(backoff * 2, 30)
                continue

            try:
                with requests.get(
                    f"{EVENTS_HOST}/stream",
                    params={"ticket": ticket, "alerts": "1"},
                    headers={
                        "User-Agent": "Mozilla/5.0",
                        "Accept": "text/event-stream",
                        "Cache-Control": "no-cache",
                        "Origin": WIDGET_HOST,
                        "Referer": WIDGET_HOST + "/",
                    },
                    stream=True,
                    timeout=(10, 300),
                ) as resp:
                    self._active_resp = resp
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP {resp.status_code}")

                    self.logger.info("🌐 Połączono z Tipply (SSE).")
                    backoff = 1

                    ev = None
                    for raw in resp.iter_lines(chunk_size=1024):
                        if not self.is_running or self.stop_event.is_set():
                            break
                        if raw is None:
                            continue

                        line = raw.decode("utf-8", "replace")

                        if line == "":
                            ev = None
                        elif line.startswith(":"):
                            continue
                        elif line.startswith("event:"):
                            ev = line[6:].strip()
                        elif line.startswith("data:") and ev == "alert":
                            try:
                                self.handle_alert(json.loads(line[5:].strip()))
                            except json.JSONDecodeError:
                                self.logger.warning("⚠️ Nieparsowalny alert SSE.")
            except Exception as e:
                if self.is_running and not self.stop_event.is_set():
                    self.logger.warning(f"⚠️ Błąd strumienia Tipply: {e}")
                    if "403" in str(e):
                        self.session.refresh(force=True, allow_cdp=True)
            finally:
                self._active_resp = None

            if self.is_running and not self.stop_event.is_set():
                self.logger.info("ℹ️ Wznawianie połączenia...")
                if self.stop_event.wait(backoff):
                    break
                backoff = min(backoff * 2, 30)

        self.update_status(False)
        self.logger.info("⏹ Mostek został pomyślnie zatrzymany.")

    def resolve_email(self, data, tip_id, nick, amount_pln):
        """Kolejność: payload alertu -> cache historii -> zapytanie na żywo."""
        email = (data.get("email") or "").strip()
        if email:
            return email, "alert"

        for key in (str(tip_id), str(data.get("payment_id") or "")):
            if key and key in self.email_cache:
                return self.email_cache[key], "cache"

        if self.session.token:
            email = self.session.fetch_real_email(
                tip_id=tip_id,
                payment_id=data.get("payment_id"),
                nickname=nick,
                amount_pln=amount_pln,
                max_attempts=4
            )
            if email:
                self.email_cache[str(tip_id)] = email
                return email, "historia"

        return "", "brak"

    def handle_alert(self, data):
        try:
            tip_id = data.get("payment_id") or data.get("id")
            nick = data.get("nickname") or "Widz"
            amount_pln = float(data.get("amount", 0)) / 100.0
            message = data.get("message", "")

            if not tip_id or tip_id in self.processed_tips or amount_pln <= 0:
                return

            self.logger.info(f"🔔 DONEJT: {nick} - {amount_pln:.2f} PLN")

            email, source = self.resolve_email(data, tip_id, nick, amount_pln)

            if email:
                self.logger.info(f"📧 E-mail z: {source}")
            else:
                clean_nick = re.sub(r'[^a-zA-Z0-9]', '', nick).lower() or "widz"
                email = f"{clean_nick}_{str(tip_id)[:8]}@tipply.pl"
                self.logger.info("ℹ️ Adres zastępczy (brak sesji lub wpisu w historii)")

            self.send_to_streamelements(nick, amount_pln, message, email, tip_id)

            self.processed_tips.add(tip_id)
            if len(self.processed_tips) > 2000:
                self.processed_tips = set(list(self.processed_tips)[-1000:])
        except Exception as ex:
            self.logger.error(f"🔥 Błąd przetwarzania donejta: {ex}")

    def send_to_streamelements(self, user, amount, message, tip_email, payment_id):
        url = f"https://api.streamelements.com/kappa/v2/tips/{self.config['se_channel_id']}"
        headers = {
            "Authorization": f"Bearer {self.config['se_jwt']}",
            "Content-Type": "application/json"
        }
        data = {
            "user": {"username": user, "email": tip_email},
            "provider": "tipply_bridge_by_SZABLIX",
            "amount": amount,
            "currency": "PLN",
            "message": message or "",
            "imported": True,
            "transactionId": str(payment_id) if payment_id else None
        }

        for attempt in range(4):
            if not self.is_running:
                return
            try:
                r = requests.post(url, json=data, headers=headers, timeout=8)
                if 200 <= r.status_code < 300:
                    self.logger.info(f"✅ Przekazano do StreamElements ({amount:.2f} PLN)")
                    return
                if r.status_code in (401, 403):
                    self.logger.error("🔥 StreamElements odrzucił JWT (401/403).")
                    return
                if 400 <= r.status_code < 500 and r.status_code != 429:
                    msg = ""
                    try:
                        msg = r.json().get("message", "")
                    except Exception:
                        pass
                    self.logger.error(f"🔥 StreamElements odrzucił żądanie ({r.status_code}): {msg}")
                    return
                self.logger.warning(f"⚠️ StreamElements {r.status_code}, próba {attempt + 1}/4")
            except Exception:
                self.logger.warning(f"⚠️ Błąd sieci przy wysyłce do SE, próba {attempt + 1}/4")

            if self.stop_event.wait(1 + attempt):
                return

        self.logger.error(f"🔥 Nie udało się przekazać donejta (tx: {payment_id})")

    # --- SYSTEM TRAY ---
    def create_image(self):
        icon_path = "logo.ico"
        if hasattr(sys, '_MEIPASS'):
            icon_path = os.path.join(sys._MEIPASS, "logo.ico")
        try:
            return Image.open(icon_path)
        except Exception:
            self.logger.warning("Nie znaleziono logo.ico, ładuję ikonę domyślną.")
            image = Image.new('RGB', (64, 64), color=(30, 30, 30))
            draw = ImageDraw.Draw(image)
            draw.text((16, 24), "TB", fill=(46, 204, 113))
            return image

    def hide_window(self):
        self.root.withdraw()
        menu = pystray.Menu(
            pystray.MenuItem('Pokaż okno', self.show_window_from_tray, default=True),
            pystray.MenuItem('Zakończ program', self.quit_app_entirely)
        )
        self.tray_icon = pystray.Icon("TipplyBridge", self.create_image(), "Tipply Bridge", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def show_window_from_tray(self, icon=None, item=None):
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        self.root.after(0, self.root.deiconify)


if __name__ == "__main__":
    try:
        root = ctk.CTk()
        app = TipplyBridgeApp(root)
        root.mainloop()
    except KeyboardInterrupt:
        print("\n[!] Wykryto Ctrl+C. Trwa bezpieczne zamykanie mostu...")
        if 'app' in locals():
            app.quit_app_entirely()
    except Exception as e:
        print(f"\n[X] Wystąpił błąd krytyczny: {e}")
