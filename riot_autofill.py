r"""Riot Autofill - one-click sign-in for all your Riot accounts (Windows).

Double-click an account and pick League of Legends, Teamfight Tactics or
VALORANT. It opens Riot Client (restarting it if a different account is signed
in), types that account's username and password, and starts the game.

Passwords are stored in Windows Credential Manager, never in a plain file.
The account list lives in %APPDATA%\RiotAutofill\accounts.json.

Setup:  pip install comtypes keyring psutil
Run:    pythonw riot_autofill.py
Exe:    pip install pyinstaller
        pyinstaller --onefile --noconsole --name RiotAutofill riot_autofill.py

If nothing gets typed: Riot Client is probably running as admin, so run this
as admin too (Windows blocks keystrokes from normal apps to admin apps).
"""

import base64
import ctypes
import http.client
import json
import os
import queue
import re
import ssl
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import urllib.error
import urllib.request
from ctypes import wintypes
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import keyring
import psutil
from keyring.backends.Windows import WinVaultKeyring
from keyring.errors import PasswordDeleteError

if sys.platform != "win32":
    sys.exit("Riot Autofill only runs on Windows.")

TITLE = "Riot Autofill"
SERVICE = "RiotAutofill"  # Credential Manager entries end in "RiotAutofill"
DATA_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "RiotAutofill"
CONFIG = DATA_DIR / "accounts.json"
RIOT_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Riot Games" / "Riot Client"
RIOT_SETTINGS = RIOT_DIR / "Data" / "RiotGamesPrivateSettings.yaml"
RIOT_LOCKFILE = RIOT_DIR / "Config" / "lockfile"  # name:pid:port:password:protocol of the local API
NO_CLIENT = "Couldn't find RiotClientServices.exe. Set it under Settings > Riot Client location."
CANCELLED = "Cancelled."

LEAGUE, TFT, VALORANT = "league_of_legends", "teamfighttactics", "valorant"  # Riot Client product ids
GAME_NAMES = {LEAGUE: "League of Legends", TFT: "Teamfight Tactics", VALORANT: "VALORANT"}
GAME_PROCS = {LEAGUE: {"leagueclient.exe", "leagueclientux.exe", "league of legends.exe"},
              TFT: {"tftclient.exe"},  # TFT's own client since November 2026
              VALORANT: {"valorant.exe", "valorant-win64-shipping.exe"}}

CLIENT_UI = {"riot client.exe", "riotclientux.exe"}  # the processes that show the sign-in window
CLIENT = CLIENT_UI | {"riotclientservices.exe"}
GAMES = set().union(*GAME_PROCS.values()) | {"leagueclientuxrender.exe"}
EVERYTHING = CLIENT | GAMES | {"riotclientuxrender.exe", "riotclientcrashhandler.exe"}

# Colors and fonts
FONT = "Segoe UI"
BG, PANEL, FIELD, BORDER = "#0f1419", "#171d24", "#1e252e", "#2a333e"
HOVER, SELECT = "#1f2731", "#2b3644"
TEXT, MUTED, WHITE = "#e9edf2", "#8a95a3", "#ffffff"
RED, RED_HOVER, RED_DOWN = "#ff4655", "#ff5f6c", "#e03a48"
GOLD, GOLD_HOVER, GOLD_DOWN, NAVY = "#c8aa6e", "#d6bb84", "#b39459", "#0a1428"
VIOLET, VIOLET_HOVER, VIOLET_DOWN = "#7c5cff", "#8e73ff", "#6a49ea"
BTN, BTN_HOVER, BTN_DOWN = "#232b35", "#2c3642", "#1b222b"


class Fail(Exception):
    """Something to show the user as-is."""


# ---------------------------------------------------------------- Win32 bits

user32 = ctypes.WinDLL("user32", use_last_error=True)


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):  # unused, but it sets the size of INPUT
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ["u"]
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
for _name in ("IsWindowVisible", "IsIconic", "GetWindowTextLengthW", "BringWindowToTop", "SetForegroundWindow"):
    getattr(user32, _name).argtypes = [wintypes.HWND]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
user32.MonitorFromPoint.restype = wintypes.HANDLE
user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, wintypes.UINT]

INPUT_KEYBOARD, KEYUP, UNICODE = 1, 0x0002, 0x0004
VK_TAB, VK_RETURN, VK_CONTROL, VK_A = 0x09, 0x0D, 0x11, 0x41
SW_RESTORE = 9

# UI Automation ids (UIAutomationClient.h)
TREE_DESCENDANTS = 4         # TreeScope_Descendants
PROP_CONTROL_TYPE = 30003    # UIA_ControlTypePropertyId
EDIT = 50004                 # UIA_EditControlTypeId


def procs(names):
    return [p for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() in names]


def window_pid(hwnd):
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def client_windows():
    """Visible top-level windows owned by the Riot Client UI process."""
    pids = {p.pid for p in procs(CLIENT_UI)}
    found = []

    def check(hwnd, _):
        if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) and window_pid(hwnd) in pids:
            found.append(hwnd)
        return True

    if pids:
        user32.EnumWindows(WNDENUMPROC(check), 0)
    return found


def find_riot_client():
    candidates = []
    installs = Path(os.environ.get("ProgramData") or r"C:\ProgramData", "Riot Games", "RiotClientInstalls.json")
    try:
        data = json.loads(installs.read_text(encoding="utf-8-sig"))
        candidates += [data.get("rc_live"), data.get("rc_default")]
    except (OSError, ValueError, AttributeError):
        pass
    candidates += [rf"{d}:\Riot Games\Riot Client\RiotClientServices.exe" for d in "CDEFG"]
    for path in candidates:
        if isinstance(path, str) and os.path.isfile(path):
            return os.path.normpath(path)
    return None


def launch(client, game=None):
    """Start Riot Client, or bring it up if it's already running. With a game,
    it opens on that game's page."""
    args = [client] + ([f"--launch-product={game}", "--launch-patchline=live"] if game else [])
    subprocess.Popen(args, cwd=os.path.dirname(client), close_fds=True,
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


def close_riot():
    running = procs(EVERYTHING)
    for p in running:
        try:
            p.kill()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(running, timeout=10)
    if alive:
        names = ", ".join(sorted({p.info["name"] for p in alive}))
        raise Fail(f"Couldn't close {names}. Close it yourself and try again.")
    time.sleep(1)


# The top-level "riot-login:" block: every indented line after it (blank lines too,
# as long as more indented lines follow).
KEPT_SIGNIN = re.compile(r"^riot-login:[ \t]*\r?\n(?:[ \t]+[^\r\n]*(?:\r?\n|$)|\r?\n(?=[ \t]))*", re.M)


def forget_kept_signin():
    """Undo "Stay signed in" so the client opens on the sign-in screen instead of
    logging back into the last account. Only the riot-login block is touched."""
    try:
        with open(RIOT_SETTINGS, encoding="utf-8", newline="") as f:
            text = f.read()
        m = KEPT_SIGNIN.search(text)
        if m and "ssid" in m.group():
            nl = "\r\n" if "\r\n" in text else "\n"
            with open(RIOT_SETTINGS, "w", encoding="utf-8", newline="") as f:
                f.write(f"{text[:m.start()]}riot-login:{nl}    persist: null{nl}{text[m.end():]}")
    except OSError:
        pass


# ------------------------------------------------- Riot Client's local API

# Riot Client serves this API on 127.0.0.1 only. Nothing secret goes over it (the
# password comes from the client's own lockfile and only works for that session),
# so its self-signed certificate isn't checked. No proxy: it's this PC.
_LOCAL_TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
_LOCAL_TLS.check_hostname = False
_LOCAL_TLS.verify_mode = ssl.CERT_NONE
try:
    _LOCAL_TLS.set_ciphers("DEFAULT:@SECLEVEL=1")  # don't refuse the client's certificate over key size
except ssl.SSLError:
    pass
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=_LOCAL_TLS))


def riot_api(method, path):
    """(status, body) from Riot Client's local API, or None if it isn't answering."""
    try:
        _, _, port, password, scheme = RIOT_LOCKFILE.read_text(encoding="utf-8").strip().split(":")[:5]
    except (OSError, ValueError):
        return None
    req = urllib.request.Request(f"{scheme}://127.0.0.1:{port}{path}", method=method)
    req.add_header("Authorization", "Basic " + base64.b64encode(f"riot:{password}".encode()).decode())
    req.add_header("Accept", "application/json")
    try:
        with _LOCAL.open(req, timeout=4) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (OSError, ValueError, http.client.HTTPException):
        return None


def _decode_userinfo(raw):
    """Riot sends userinfo as JSON, a JSON string, or a JWT; return the dict inside."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = raw.decode("utf-8", "ignore").strip()
    try:
        if isinstance(data, str):
            parts = data.split(".")
            if len(parts) == 3 and not data.startswith("{"):
                data = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            else:
                data = json.loads(data)
        if isinstance(data, dict) and isinstance(data.get("userInfo"), str):
            data = json.loads(data["userInfo"])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def signed_in_user():
    res = riot_api("GET", "/riot-client-auth/v1/userinfo")
    info = _decode_userinfo(res[1]) if res and res[0] == 200 else None
    if not info:
        return None
    acct = info.get("acct") if isinstance(info.get("acct"), dict) else {}
    name = info.get("username") or info.get("preferred_username") or acct.get("username")
    return str(name) if name else None


def riot_session():
    """("signed-in", username or None), ("signed-out", None) or ("unknown", None)."""
    res = riot_api("GET", "/rso-auth/v1/authorization")
    if res is None:
        return "unknown", None
    if res[0] == 200:
        return "signed-in", signed_in_user()
    return ("signed-out" if res[0] == 404 else "unknown"), None


def game_running(game):
    """True if the game's process is up, or Riot Client lists a session for it."""
    if procs(GAME_PROCS[game]):
        return True
    res = riot_api("GET", "/product-session/v1/external-sessions")
    try:
        sessions = json.loads(res[1]) if res and res[0] == 200 else {}
    except ValueError:
        return False
    return isinstance(sessions, dict) and any(
        isinstance(s, dict) and s.get("productId") == game for s in sessions.values())


# ----------------------------------------------------- reading the sign-in form

_uia = None


def uia():
    global _uia
    if _uia is None:
        sys.coinit_flags = 0  # COINIT_MULTITHREADED; comtypes reads this when imported
        try:
            import comtypes.client
            mod = comtypes.client.GetModule("UIAutomationCore.dll")
            _uia = comtypes.client.CreateObject(mod.CUIAutomation, interface=mod.IUIAutomation)
        except Exception as e:
            raise Fail(f"Windows UI Automation isn't available ({e}). Run: pip install comtypes")
    return _uia


def login_fields(hwnd):
    """(username box, password box) if this window is showing the sign-in form."""
    auto = uia()
    try:
        boxes = auto.ElementFromHandle(hwnd).FindAll(
            TREE_DESCENDANTS, auto.CreatePropertyCondition(PROP_CONTROL_TYPE, EDIT))
        prev = None
        for i in range(boxes.Length if boxes else 0):
            box = boxes.GetElement(i)
            if box.CurrentIsPassword:
                return (prev, box) if prev else None
            prev = box
    except Exception:  # window closed mid-query, page still loading, ...
        pass
    return None


def find_form(timeout, cancel, settle=0.0):
    """Wait for the sign-in form. It has to stay up for `settle` seconds so we
    don't type into a page that's still loading."""
    end = time.monotonic() + timeout
    since = None
    while True:
        if cancel.is_set():
            raise Fail(CANCELLED)
        hit = None
        for hwnd in client_windows():
            fields = login_fields(hwnd)
            if fields:
                hit = (hwnd, *fields)
                break
        now = time.monotonic()
        since = (since or now) if hit else None
        if hit and now - since >= settle:
            return hit
        if now >= end:
            return None
        time.sleep(0.5)


# ---------------------------------------------------------------- typing

def _key(vk=0, scan=0, flags=0):
    return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags))


def send(*events):
    batch = (INPUT * len(events))(*events)
    if user32.SendInput(len(events), batch, ctypes.sizeof(INPUT)) != len(events):
        raise Fail("Windows rejected the simulated keystrokes.")


def tap(vk):
    send(_key(vk), _key(vk, flags=KEYUP))


def select_all():
    send(_key(VK_CONTROL), _key(VK_A), _key(VK_A, flags=KEYUP), _key(VK_CONTROL, flags=KEYUP))


def type_text(text, guard=lambda: None):
    raw = text.encode("utf-16-le")
    for i in range(0, len(raw), 2):  # raw characters: no keyboard-layout or Caps Lock surprises
        guard()
        unit = int.from_bytes(raw[i:i + 2], "little")
        send(_key(scan=unit, flags=UNICODE), _key(scan=unit, flags=UNICODE | KEYUP))
        time.sleep(0.008)


def bring_to_front(hwnd):
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    me = threading.get_native_id()
    for _ in range(6):
        fg = user32.GetForegroundWindow()
        if fg == hwnd:
            return True
        # Windows only lets the foreground app hand out focus; borrow its input state.
        fg_thread = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = bool(fg_thread) and fg_thread != me and user32.AttachThreadInput(me, fg_thread, True)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        if attached:
            user32.AttachThreadInput(me, fg_thread, False)
        time.sleep(0.25)
    return user32.GetForegroundWindow() == hwnd


def fill(hwnd, user_box, _pass_box, username, password, cancel):
    client = {p.pid for p in procs(CLIENT_UI)}

    def check():  # never type unless Riot Client is the window receiving the keys
        if cancel.is_set():
            raise Fail(CANCELLED)
        fg = user32.GetForegroundWindow()
        if not fg or window_pid(fg) not in client:
            raise Fail("Riot Client lost focus, so typing stopped. Try again without clicking away.")

    if not bring_to_front(hwnd):
        raise Fail("Couldn't bring Riot Client to the front. Click on it once, then try again.")
    try:
        user_box.SetFocus()
    except Exception:
        pass  # the username box has focus by default anyway
    time.sleep(0.2)
    check()
    select_all()
    type_text(username, check)
    time.sleep(0.2)
    check()
    tap(VK_TAB)
    time.sleep(0.25)
    try:
        stuck = bool(user_box.CurrentHasKeyboardFocus)
    except Exception:
        stuck = False
    if stuck:  # Tab didn't leave the username box; don't type the password where it shows
        raise Fail("Couldn't move to the password box. Try again.")
    check()
    select_all()
    type_text(password, check)  # focus is re-checked before every character
    time.sleep(0.2)
    check()
    tap(VK_RETURN)


# ---------------------------------------------------------------- the job

def wait_for_signin(cancel, timeout=180):
    """After the login is sent: "signed-in", "stuck" (the sign-in form stayed up:
    wrong password or a captcha), "unknown" (the local API never answered) or
    "timeout". Waiting covers verification codes, which the user types."""
    start = time.monotonic()
    form_since = None
    answered = False
    while time.monotonic() - start < timeout:
        if cancel.is_set():
            raise Fail(CANCELLED)
        state, _ = riot_session()
        if state == "signed-in":
            return "signed-in"
        answered = answered or state == "signed-out"
        now = time.monotonic()
        if any(login_fields(h) for h in client_windows()):
            form_since = form_since or now
            if now - form_since >= 30:
                return "stuck"
        else:
            form_since = None
        if not answered and now - start >= 20:
            return "unknown"
        time.sleep(1)
    return "timeout"


def start_game(game, cancel, say):
    """Ask Riot Client to start the game (what its Play button does) until it's up."""
    name = GAME_NAMES[game]
    if game_running(game):
        return "done", f"{name} is already open."
    say(f"Starting {name}...")
    start, tries, last = time.monotonic(), 0, None
    while time.monotonic() - start < 90:
        if cancel.is_set():
            raise Fail(CANCELLED)
        if game_running(game):
            return "done", f"{name} is starting."
        now = time.monotonic()
        if tries < 3 and (last is None or now - last >= 12):
            riot_api("POST", f"/product-launcher/v1/products/{game}/patchlines/live")
            tries, last = tries + 1, now
        time.sleep(1)
    return "done", f"Signed in, but {name} didn't start on its own (it may be updating). Press Play in Riot Client."


def after_login(acct, game, client, cancel, say):
    label = acct["label"] or acct["username"]
    if not game:
        return "done", f"Sent login for {label}."
    name = GAME_NAMES[game]
    say("Signing in... if Riot asks for a code, type it in Riot Client.")
    result = wait_for_signin(cancel)
    if result == "signed-in":
        return start_game(game, cancel, say)
    if result == "stuck":
        raise Fail(f"Still on the sign-in screen. Check the password (or finish the captcha), "
                   f"then press Play for {name}.")
    if result == "unknown" and client:
        launch(client, game)  # at least land on the game's page
    return "done", f"Sent login for {label}. Press Play in Riot Client to start {name}."


def sign_in_job(acct, password, client, restart, game, cancel, say):
    """Runs on the worker thread. Returns ("done", msg) or ("ask_restart", info)."""
    uia()  # fail early if UI Automation is missing
    label = acct["label"] or acct["username"]
    if not restart and procs(CLIENT):
        state, user = riot_session()
        if state == "signed-in":
            if user and user.lower() == acct["username"].lower():  # already this account
                if game:
                    return start_game(game, cancel, say)
                if client:
                    launch(client)
                return "done", f"Already signed in as {label}."
            return "ask_restart", (acct, game, user, bool(procs(GAMES)))
        say("Riot Client is open, looking for the sign-in screen...")
        if client_windows():
            form = find_form(4, cancel, settle=0.5)
        elif client:
            launch(client, game)  # brings up a client that's hidden in the tray
            form = find_form(12, cancel, settle=1)
        else:
            form = None
        if not form:
            return "ask_restart", (acct, game, None, bool(procs(GAMES)))
    else:
        if not client:
            raise Fail(NO_CLIENT)
        if restart:
            say("Closing Riot Client...")
            close_riot()
        forget_kept_signin()
        say("Starting Riot Client...")
        launch(client, game)
        say("Waiting for the sign-in screen...")
        form = find_form(180, cancel, settle=2)
        if not form:
            raise Fail("The sign-in screen never showed up. If Riot Client was updating, try again.")
    say("Typing your login, hands off the keyboard for a sec...")
    fill(*form, acct["username"], password, cancel)
    return after_login(acct, game, client, cancel, say)


# ---------------------------------------------------------------- storage

def load_config():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    cfg.setdefault("accounts", [])
    cfg.setdefault("riot_client", "")
    return cfg


def save_config(cfg):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG)


def get_password(username):
    return keyring.get_password(SERVICE, username.lower())


def set_password(username, password):
    keyring.set_password(SERVICE, username.lower(), password)


def delete_password(username):
    try:
        keyring.delete_password(SERVICE, username.lower())
    except PasswordDeleteError:
        pass


# ---------------------------------------------------------------- look and feel

def apply_theme(root):
    """Dark ttk theme built on 'clam', so no extra packages are needed."""
    style = ttk.Style(root)
    style.theme_use("clam")
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
        try:
            tkfont.nametofont(name).configure(family=FONT, size=10)
        except tk.TclError:
            pass
    root.configure(background=BG)
    root.option_add("*Menu.background", PANEL)
    root.option_add("*Menu.foreground", TEXT)
    root.option_add("*Menu.activeBackground", SELECT)
    root.option_add("*Menu.activeForeground", WHITE)

    style.configure(".", background=BG, foreground=TEXT, bordercolor=BORDER, lightcolor=BG, darkcolor=BG,
                    troughcolor=PANEL, focuscolor=BG, selectbackground=SELECT, selectforeground=WHITE,
                    insertcolor=TEXT, font=(FONT, 10))
    style.configure("TFrame", background=BG)
    style.configure("Panel.TFrame", background=PANEL)
    style.configure("TLabel", background=BG, foreground=TEXT)
    style.configure("Muted.TLabel", foreground=MUTED, font=(FONT, 9))
    style.configure("Title.TLabel", font=(FONT, 17, "bold"))
    style.configure("DialogTitle.TLabel", font=(FONT, 13, "bold"))
    style.configure("Empty.TLabel", background=PANEL, foreground=MUTED, justify="center")

    def button(name, bg, hover, down, fg, **extra):
        style.configure(name, background=bg, foreground=fg, bordercolor=bg, lightcolor=bg, darkcolor=bg,
                        relief="flat", padding=(14, 7), **extra)
        style.map(name, background=[("pressed", down), ("active", hover)],
                  lightcolor=[("pressed", down), ("active", hover)],
                  darkcolor=[("pressed", down), ("active", hover)],
                  bordercolor=[("focus", TEXT), ("pressed", down), ("active", hover)])

    button("TButton", BTN, BTN_HOVER, BTN_DOWN, TEXT)
    style.configure("TButton", width=-7, padding=(12, 7))  # same minimum width for Add / Edit / Remove
    button("Accent.TButton", RED, RED_HOVER, RED_DOWN, WHITE, font=(FONT, 10, "bold"))
    for name, colors in (("League", (GOLD, GOLD_HOVER, GOLD_DOWN, NAVY)),
                         ("Tft", (VIOLET, VIOLET_HOVER, VIOLET_DOWN, WHITE)),
                         ("Valorant", (RED, RED_HOVER, RED_DOWN, WHITE))):
        button(f"{name}.TButton", *colors, font=(FONT, 11, "bold"))
        style.configure(f"{name}.TButton", padding=(8, 18), justify="center", width=11)
    style.configure("Link.TButton", background=BG, foreground=MUTED, bordercolor=BG, lightcolor=BG,
                    darkcolor=BG, relief="flat", padding=(6, 4), width=0)
    style.map("Link.TButton", foreground=[("active", TEXT)], background=[("active", BG)],
              bordercolor=[("focus", BORDER)], lightcolor=[("active", BG)], darkcolor=[("active", BG)])

    line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
    style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT, bordercolor=PANEL,
                    lightcolor=PANEL, darkcolor=PANEL, borderwidth=0, rowheight=int(line * 2.1))
    style.map("Treeview", background=[("selected", SELECT)], foreground=[("selected", WHITE)])
    style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])  # no border
    style.configure("Treeview.Heading", background=PANEL, foreground=MUTED, bordercolor=PANEL,
                    lightcolor=PANEL, darkcolor=PANEL, relief="flat", font=(FONT, 9, "bold"), padding=(0, 6))
    style.map("Treeview.Heading", background=[("active", PANEL)], foreground=[("active", TEXT)])
    style.configure("Vertical.TScrollbar", background=BTN, troughcolor=PANEL, bordercolor=PANEL,
                    lightcolor=BTN, darkcolor=BTN, arrowcolor=MUTED, gripcount=0)
    style.map("Vertical.TScrollbar", background=[("active", BTN_HOVER)])

    style.configure("TEntry", fieldbackground=FIELD, foreground=TEXT, bordercolor=BORDER, lightcolor=FIELD,
                    darkcolor=FIELD, insertcolor=TEXT, padding=6)
    style.map("TEntry", bordercolor=[("focus", RED)], lightcolor=[("focus", FIELD)])
    style.configure("TCheckbutton", background=BG, foreground=MUTED, indicatorbackground=FIELD,
                    indicatorforeground=WHITE, upperbordercolor=BORDER, lowerbordercolor=BORDER)
    style.map("TCheckbutton", background=[("active", BG)], foreground=[("active", TEXT)],
              indicatorbackground=[("selected", RED), ("active", FIELD)])


def work_area():
    """(left, top, right, bottom) of the screen the mouse is on, minus the taskbar."""
    try:
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        info = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
        if user32.GetMonitorInfoW(user32.MonitorFromPoint(pt, 2), ctypes.byref(info)):  # 2 = nearest
            r = info.rcWork
            if r.right > r.left and r.bottom > r.top:
                return r.left, r.top, r.right, r.bottom
    except Exception:
        pass
    return None


def dark_title_bar(win):
    """Windows 10/11: a dark title bar that matches the app. Harmless elsewhere."""
    try:
        win.update_idletasks()
        hwnd = user32.GetParent(win.winfo_id())
        dwm = ctypes.windll.dwmapi
        on = ctypes.c_int(1)
        if dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(on), 4):  # DWMWA_USE_IMMERSIVE_DARK_MODE
            dwm.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(on), 4)  # same thing on older Windows 10
        color = ctypes.c_int(int(BG[5:7] + BG[3:5] + BG[1:3], 16))  # COLORREF is 0x00BBGGRR
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(color), 4)  # DWMWA_CAPTION_COLOR (Windows 11)
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x27)  # redraw the frame now (NOSIZE|NOMOVE|NOZORDER|FRAMECHANGED)
    except Exception:
        pass


# ---------------------------------------------------------------- window

class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.jobs = queue.Queue()
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.busy = False
        self.hovered = None
        threading.Thread(target=self.worker, daemon=True).start()

        root.title(TITLE)
        self.scale = root.winfo_fpixels("1i") / 96  # Windows display scaling (1.0 at 100%)
        apply_theme(root)
        root.minsize(self.px(380), self.px(320))

        frame = ttk.Frame(root, padding=(self.px(18), self.px(14), self.px(18), self.px(12)))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)

        header = ttk.Frame(frame)
        header.grid(row=0, column=0, sticky="ew", pady=(0, self.px(12)))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text=TITLE, style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, text="Double-click an account to sign in and play.", style="Muted.TLabel").grid(
            row=1, column=0, sticky="w")
        self.settings_btn = ttk.Button(header, text="Settings", style="Link.TButton", command=self.open_settings,
                                       takefocus=False)
        self.settings_btn.grid(row=0, column=1, rowspan=2, sticky="ne")
        self.settings_menu = tk.Menu(root, tearoff=False)
        self.settings_menu.add_command(label="Riot Client location...", command=self.pick_client)

        panel = ttk.Frame(frame, style="Panel.TFrame", padding=self.px(6))
        panel.grid(row=1, column=0, sticky="nsew")
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(panel, columns=("name", "user"), show="headings", selectmode="browse")
        self.tree.heading("name", text="  ACCOUNT", anchor="w")
        self.tree.heading("user", text="  USERNAME", anchor="w")
        self.tree.column("name", anchor="w", width=self.px(200))
        self.tree.column("user", anchor="w", width=self.px(170))
        self.tree.tag_configure("hover", background=HOVER)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(panel, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")

        def autohide(first, last):  # only show the scrollbar when the list doesn't fit
            if float(first) <= 0 and float(last) >= 1:
                scroll.grid_remove()
            else:
                scroll.grid()
            scroll.set(first, last)

        self.tree.configure(yscrollcommand=autohide)
        self.empty = ttk.Label(panel, text="No accounts yet.\nClick Add to save one.", style="Empty.TLabel")
        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Return>", lambda e: self.choose_and_sign_in())
        self.tree.bind("<Delete>", lambda e: self.remove())
        self.tree.bind("<Motion>", self.on_hover)
        self.tree.bind("<Leave>", lambda e: self.set_hover(None))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.set_hover(self.hovered))

        bar = ttk.Frame(frame)
        bar.grid(row=2, column=0, sticky="ew", pady=(self.px(12), 0))
        self.go = ttk.Button(bar, text="Sign in", style="Accent.TButton", command=self.go_or_cancel, width=-9)
        self.go.pack(side="left")
        for text, command in (("Remove", self.remove), ("Edit", self.edit), ("Add", self.add)):
            ttk.Button(bar, text=text, command=command).pack(side="right", padx=(self.px(6), 0))

        self.status = tk.StringVar(value="Ready." if self.client_path() else NO_CLIENT)
        ttk.Label(frame, textvariable=self.status, style="Muted.TLabel", wraplength=self.px(430)).grid(
            row=3, column=0, sticky="w", pady=(self.px(10), 0))

        self.refresh()
        self.place_centered(self.px(500), self.px(480))
        root.deiconify()
        dark_title_bar(root)
        self.tree.focus_set()
        root.after(100, self.poll)

    def px(self, n):
        return int(n * self.scale)

    def place_centered(self, w, h):
        area = work_area()
        if area is None:
            area = (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight())
        left, top, right, bottom = area
        x = left + max(0, (right - left - w) // 2)
        y = top + max(0, (bottom - top - h) // 2)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    # accounts

    def refresh(self, select=None):
        accounts = self.cfg["accounts"]
        accounts.sort(key=lambda a: (a["label"] or a["username"]).lower())
        self.hovered = None
        self.tree.delete(*self.tree.get_children())
        for i, a in enumerate(accounts):
            self.tree.insert("", "end", iid=f"a{i}", values=("  " + (a["label"] or a["username"]),
                                                              "  " + a["username"]))
        if accounts:
            self.empty.place_forget()
            item = "a%d" % next((i for i, a in enumerate(accounts) if a is select), 0)
            self.tree.selection_set(item)
            self.tree.focus(item)
            self.tree.see(item)
        else:
            self.empty.place(relx=0.5, rely=0.5, anchor="center")

    def selected(self):
        sel = self.tree.selection()
        return self.cfg["accounts"][int(str(sel[0])[1:])] if sel else None

    def set_hover(self, item):
        if self.hovered and self.tree.exists(self.hovered):
            self.tree.item(self.hovered, tags=())
        self.hovered = item
        if item and self.tree.exists(item) and item not in self.tree.selection():
            self.tree.item(item, tags=("hover",))

    def on_hover(self, event):
        item = self.tree.identify_row(event.y) or None
        if item != self.hovered:
            self.set_hover(item)

    def add(self):
        self.account_dialog()

    def edit(self):
        acct = self.selected()
        if acct:
            self.account_dialog(acct)

    def remove(self):
        acct = self.selected()
        if acct and messagebox.askyesno(TITLE, f"Remove {acct['label'] or acct['username']}?", parent=self.root):
            try:
                delete_password(acct["username"])
            except Exception:
                pass
            self.cfg["accounts"].remove(acct)
            save_config(self.cfg)
            self.refresh()

    # dialogs

    def new_dialog(self, title):
        d = tk.Toplevel(self.root)
        d.withdraw()
        d.title(title)
        d.configure(background=BG)
        d.transient(self.root)
        d.resizable(False, False)
        body = ttk.Frame(d, padding=(self.px(20), self.px(16)))
        body.pack(fill="both", expand=True)
        return d, body

    def show_modal(self, d):
        d.update_idletasks()
        w, h = d.winfo_reqwidth(), d.winfo_reqheight()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 3
        d.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        d.deiconify()
        dark_title_bar(d)
        try:
            d.wait_visibility()
            d.grab_set()
        except tk.TclError:
            pass
        d.wait_window()

    def pick_game(self, acct):
        """Ask which game to play. Returns a product id, "" for Riot Client only,
        or None if the dialog was closed."""
        label = acct["label"] or acct["username"]
        d, body = self.new_dialog(f"Sign in as {label}")
        choice = {}

        def pick(game):
            choice["game"] = game
            d.destroy()

        ttk.Label(body, text=label, style="DialogTitle.TLabel").pack(anchor="w")
        ttk.Label(body, text="What are you playing?", style="Muted.TLabel").pack(anchor="w", pady=(0, self.px(12)))
        row = ttk.Frame(body)
        row.pack(fill="x")
        games = ((LEAGUE, "League of\nLegends", "League"), (TFT, "Teamfight\nTactics", "Tft"),
                 (VALORANT, "VALORANT", "Valorant"))
        buttons = {}
        for col, (game, text, style) in enumerate(games):
            row.columnconfigure(col, weight=1, uniform="games")
            buttons[game] = ttk.Button(row, text=text, style=f"{style}.TButton", command=lambda g=game: pick(g))
            buttons[game].grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else self.px(4), 0))
        buttons[""] = ttk.Button(body, text="Just open Riot Client", style="Link.TButton", command=lambda: pick(""))
        buttons[""].pack(pady=(self.px(10), 0))
        ttk.Label(body, text="Tip: press 1, 2, 3 or 4", style="Muted.TLabel").pack(pady=(self.px(2), 0))

        order = [game for game, _, _ in games] + [""]
        for i, game in enumerate(order):
            d.bind(str(i + 1), lambda e, g=game: pick(g))
        for i, game in enumerate(order[:3]):  # arrow keys move between the game buttons
            buttons[game].bind("<Left>", lambda e, i=i: buttons[order[max(i - 1, 0)]].focus_set())
            buttons[game].bind("<Right>", lambda e, i=i: buttons[order[min(i + 1, 2)]].focus_set())
        d.bind("<Escape>", lambda e: d.destroy())
        d.bind("<Return>", lambda e: d.focus_lastfor().invoke() if isinstance(d.focus_lastfor(), ttk.Button) else None)
        buttons.get(acct.get("game", LEAGUE), buttons[LEAGUE]).focus_set()  # last game picked for this account
        self.show_modal(d)
        return choice.get("game")

    def account_dialog(self, acct=None):
        d, body = self.new_dialog("Edit account" if acct else "Add account")
        name = tk.StringVar(value=acct["label"] if acct else "")
        user = tk.StringVar(value=acct["username"] if acct else "")
        pw = tk.StringVar()
        entries = []
        for row, (text, var) in enumerate((("Name (optional)", name), ("Riot username", user), ("Password", pw))):
            ttk.Label(body, text=text, style="Muted.TLabel").grid(row=row * 2, column=0, sticky="w",
                                                                  pady=(0 if row == 0 else self.px(8), 2))
            entry = ttk.Entry(body, textvariable=var, width=34)
            entry.grid(row=row * 2 + 1, column=0, sticky="ew")
            entries.append(entry)
        pw_entry = entries[2]
        pw_entry.config(show="\u2022")
        show = tk.BooleanVar()
        ttk.Checkbutton(body, text="Show password", variable=show,
                        command=lambda: pw_entry.config(show="" if show.get() else "\u2022")
                        ).grid(row=6, column=0, sticky="w", pady=(self.px(6), 0))
        if acct:
            ttk.Label(body, text="Leave the password blank to keep the saved one.", style="Muted.TLabel").grid(
                row=7, column=0, sticky="w", pady=(self.px(4), 0))

        def save():
            label, username, secret = name.get().strip(), user.get().strip(), pw.get()
            others = [a for a in self.cfg["accounts"] if a is not acct]
            if not username:
                return messagebox.showerror(TITLE, "Enter the Riot username.", parent=d)
            if any(a["username"].lower() == username.lower() for a in others):
                return messagebox.showerror(TITLE, "That username is already saved.", parent=d)
            if not acct and not secret:
                return messagebox.showerror(TITLE, "Enter the password.", parent=d)
            try:
                if acct and acct["username"].lower() != username.lower():
                    secret = secret or get_password(acct["username"])
                    if secret:
                        set_password(username, secret)
                    delete_password(acct["username"])
                elif secret:
                    set_password(username, secret)
            except Exception as e:
                return messagebox.showerror(TITLE, f"Couldn't save the password: {e}", parent=d)
            target = acct if acct else {}
            target.update(label=label, username=username)
            if not acct:
                self.cfg["accounts"].append(target)
            save_config(self.cfg)
            self.refresh(select=target)
            d.destroy()

        buttons = ttk.Frame(body)
        buttons.grid(row=8, column=0, sticky="e", pady=(self.px(16), 0))
        ttk.Button(buttons, text="Cancel", command=d.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", style="Accent.TButton", command=save).pack(side="right", padx=(0, self.px(6)))
        d.bind("<Return>", lambda e: save())
        d.bind("<Escape>", lambda e: d.destroy())
        (entries[2] if acct else entries[0]).focus_set()
        self.show_modal(d)

    # settings

    def open_settings(self):
        b = self.settings_btn
        self.settings_menu.tk_popup(b.winfo_rootx(), b.winfo_rooty() + b.winfo_height())

    def client_path(self):
        path = self.cfg.get("riot_client")
        return path if path and os.path.isfile(path) else find_riot_client()

    def pick_client(self):
        current = self.client_path()
        path = filedialog.askopenfilename(
            parent=self.root, title="Select RiotClientServices.exe",
            initialdir=os.path.dirname(current) if current else r"C:\Riot Games",
            filetypes=[("RiotClientServices.exe", "RiotClientServices.exe"), ("Programs", "*.exe")])
        if path:
            self.cfg["riot_client"] = os.path.normpath(path)
            save_config(self.cfg)
            self.status.set("Riot Client: " + self.cfg["riot_client"])

    # signing in

    def on_double_click(self, event):
        if self.tree.identify_region(event.x, event.y) == "cell":
            self.choose_and_sign_in()

    def go_or_cancel(self):
        if self.busy:
            self.cancel.set()
            self.status.set("Cancelling...")
        else:
            self.choose_and_sign_in()

    def saved_password(self, acct):
        try:
            password = get_password(acct["username"])
        except Exception as e:
            messagebox.showerror(TITLE, f"Couldn't read the saved password: {e}", parent=self.root)
            return None
        if not password:
            messagebox.showerror(TITLE, "No saved password for this account. Use Edit to add it.", parent=self.root)
        return password

    def choose_and_sign_in(self, acct=None):
        acct = acct or self.selected()
        if self.busy or not acct or not self.saved_password(acct):
            return
        game = self.pick_game(acct)
        if game is None:
            return
        if acct.get("game") != game:
            acct["game"] = game
            save_config(self.cfg)
        self.start(acct, game)

    def start(self, acct, game, restart=False):
        password = self.saved_password(acct)
        if self.busy or not password:
            return
        self.busy = True
        self.cancel.clear()
        self.go.config(text="Cancel")
        self.jobs.put((dict(acct), password, self.client_path(), restart, game))

    def worker(self):
        while True:
            acct, password, client, restart, game = self.jobs.get()
            try:
                result = sign_in_job(acct, password, client, restart, game, self.cancel, self.say)
            except Fail as e:
                result = ("error", str(e))
            except Exception as e:  # keep the worker alive no matter what
                result = ("error", f"Unexpected error: {e!r}")
            self.events.put(result)

    def say(self, text):  # called from the worker thread; the queue hands it to Tk
        self.events.put(("status", text))

    def poll(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "status":
                    self.status.set(data)
                    continue
                self.busy = False
                self.go.config(text="Sign in")
                if kind == "done":
                    self.status.set(data)
                elif kind == "error":
                    self.status.set(data)
                    if data != CANCELLED:
                        messagebox.showerror(TITLE, data, parent=self.root)
                elif kind == "ask_restart":
                    acct, game, user, game_open = data
                    who = f"signed in as {user}" if user else "already signed in"
                    self.status.set(f"Riot Client is {who}.")
                    question = (f"Riot Client is {who}.\n\n"
                                f"Restart it and sign in as {acct['label'] or acct['username']}?")
                    if game_open:
                        question += "\n\nThis also closes the Riot game that's open."
                    if messagebox.askyesno(TITLE, question, parent=self.root):
                        self.start(acct, game, restart=True)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)


def main():
    keyring.set_keyring(WinVaultKeyring())
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on scaled displays
    except Exception:
        pass
    root = tk.Tk()
    root.withdraw()  # shown once it's built and centered
    if getattr(sys, "frozen", False):  # built exe: title bar + taskbar use the exe's own icon
        try:
            root.iconbitmap(default=sys.executable)
        except tk.TclError:
            pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
