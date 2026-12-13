r"""Riot Autofill - one-click sign-in for all your Riot accounts (Windows).

Double-click an account: it opens Riot Client (restarting it if it's already
signed in) and types that account's username and password for you.

Passwords are stored in Windows Credential Manager, never in a plain file.
The account list lives in %APPDATA%\RiotAutofill\accounts.json.

Setup:  pip install comtypes keyring psutil
Run:    pythonw riot_autofill.py      (or rename it to .pyw and double-click)
Exe:    pip install pyinstaller
        pyinstaller --onefile --noconsole --name RiotAutofill riot_autofill.py

If nothing gets typed: Riot Client is probably running as admin, so run this
as admin too (Windows blocks keystrokes from normal apps to admin apps).
"""

import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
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
RIOT_SETTINGS = (Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
                 / "Riot Games" / "Riot Client" / "Data" / "RiotGamesPrivateSettings.yaml")
NO_CLIENT = "Couldn't find RiotClientServices.exe. Set it under Settings > Riot Client location."
CANCELLED = "Cancelled."

CLIENT_UI = {"riot client.exe", "riotclientux.exe"}  # the processes that show the sign-in window
CLIENT = CLIENT_UI | {"riotclientservices.exe"}
GAMES = {"leagueclient.exe", "leagueclientux.exe", "leagueclientuxrender.exe",
         "league of legends.exe", "valorant.exe", "valorant-win64-shipping.exe"}
EVERYTHING = CLIENT | GAMES | {"riotclientuxrender.exe", "riotclientcrashhandler.exe"}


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


def launch(client):
    subprocess.Popen([client], cwd=os.path.dirname(client), close_fds=True,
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

def sign_in_job(acct, password, client, restart, cancel, say):
    """Runs on the worker thread. Returns ("done", msg) or ("ask_restart", info)."""
    uia()  # fail early if UI Automation is missing
    if not restart and procs(CLIENT):
        say("Riot Client is open, looking for the sign-in screen...")
        if client_windows():
            form = find_form(4, cancel, settle=0.5)
        elif client:
            launch(client)  # brings up a client that's hidden in the tray
            form = find_form(12, cancel, settle=1)
        else:
            form = None
        if not form:
            return "ask_restart", (acct, bool(procs(GAMES)))
    else:
        if not client:
            raise Fail(NO_CLIENT)
        if restart:
            say("Closing Riot Client...")
            close_riot()
        forget_kept_signin()
        say("Starting Riot Client...")
        launch(client)
        say("Waiting for the sign-in screen...")
        form = find_form(180, cancel, settle=2)
        if not form:
            raise Fail("The sign-in screen never showed up. If Riot Client was updating, try again.")
    say("Typing your login, hands off the keyboard for a sec...")
    fill(*form, acct["username"], password, cancel)
    return "done", f"Sent login for {acct['label'] or acct['username']}."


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


# ---------------------------------------------------------------- window

class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.jobs = queue.Queue()
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.busy = False
        threading.Thread(target=self.worker, daemon=True).start()

        root.title(TITLE)
        scale = root.winfo_fpixels("1i") / 96  # Windows display scaling (1.0 at 100%)
        px = lambda n: int(n * scale)  # noqa: E731
        root.geometry(f"{px(440)}x{px(380)}")
        root.minsize(px(360), px(260))
        line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        ttk.Style(root).configure("Treeview", rowheight=int(line * 1.6))

        menu = tk.Menu(root)
        settings = tk.Menu(menu, tearoff=False)
        settings.add_command(label="Riot Client location...", command=self.pick_client)
        menu.add_cascade(label="Settings", menu=settings)
        root.config(menu=menu)

        frame = ttk.Frame(root, padding=10)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        self.tree = ttk.Treeview(frame, columns=("name", "user"), show="headings", selectmode="browse")
        self.tree.heading("name", text="Account")
        self.tree.heading("user", text="Username")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<Double-1>", self.on_double_click)
        self.tree.bind("<Return>", lambda e: self.sign_in())
        self.tree.bind("<Delete>", lambda e: self.remove())

        bar = ttk.Frame(frame)
        bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.go = ttk.Button(bar, text="Sign in", command=self.go_or_cancel)
        self.go.pack(side="left")
        for text, command in (("Remove", self.remove), ("Edit", self.edit), ("Add", self.add)):
            ttk.Button(bar, text=text, command=command).pack(side="right", padx=(6, 0))

        self.status = tk.StringVar(value="Double-click an account to sign in." if self.client_path() else NO_CLIENT)
        ttk.Label(frame, textvariable=self.status, foreground="#555", wraplength=px(400)).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))

        self.refresh()
        self.tree.focus_set()
        root.after(100, self.poll)

    # accounts

    def refresh(self, select=None):
        accounts = self.cfg["accounts"]
        accounts.sort(key=lambda a: (a["label"] or a["username"]).lower())
        self.tree.delete(*self.tree.get_children())
        for i, a in enumerate(accounts):
            self.tree.insert("", "end", iid=f"a{i}", values=(a["label"] or a["username"], a["username"]))
        if accounts:
            item = "a%d" % next((i for i, a in enumerate(accounts) if a is select), 0)
            self.tree.selection_set(item)
            self.tree.focus(item)
            self.tree.see(item)

    def selected(self):
        sel = self.tree.selection()
        return self.cfg["accounts"][int(str(sel[0])[1:])] if sel else None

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

    def account_dialog(self, acct=None):
        d = tk.Toplevel(self.root)
        d.title("Edit account" if acct else "Add account")
        d.transient(self.root)
        d.resizable(False, False)
        d.geometry(f"+{self.root.winfo_rootx() + 40}+{self.root.winfo_rooty() + 40}")
        f = ttk.Frame(d, padding=12)
        f.pack()

        name = tk.StringVar(value=acct["label"] if acct else "")
        user = tk.StringVar(value=acct["username"] if acct else "")
        pw = tk.StringVar()
        entries = []
        for row, (text, var) in enumerate((("Name (optional)", name), ("Riot username", user), ("Password", pw))):
            ttk.Label(f, text=text).grid(row=row, column=0, sticky="w", pady=3)
            entry = ttk.Entry(f, textvariable=var, width=32)
            entry.grid(row=row, column=1, sticky="ew", pady=3, padx=(10, 0))
            entries.append(entry)
        pw_entry = entries[2]
        pw_entry.config(show="\u2022")
        show = tk.BooleanVar()
        ttk.Checkbutton(f, text="Show password", variable=show,
                        command=lambda: pw_entry.config(show="" if show.get() else "\u2022")
                        ).grid(row=3, column=1, sticky="w", padx=(10, 0))
        if acct:
            ttk.Label(f, text="Leave the password blank to keep the saved one.", foreground="#555").grid(
                row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))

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

        buttons = ttk.Frame(f)
        buttons.grid(row=5, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=d.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", command=save).pack(side="right", padx=(0, 6))
        d.bind("<Return>", lambda e: save())
        d.bind("<Escape>", lambda e: d.destroy())
        (entries[2] if acct else entries[0]).focus_set()
        try:
            d.wait_visibility()
            d.grab_set()
        except tk.TclError:
            pass
        d.wait_window()

    # settings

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
            self.sign_in()

    def go_or_cancel(self):
        if self.busy:
            self.cancel.set()
            self.status.set("Cancelling...")
        else:
            self.sign_in()

    def sign_in(self, acct=None, restart=False):
        acct = acct or self.selected()
        if self.busy or not acct:
            return
        try:
            password = get_password(acct["username"])
        except Exception as e:
            return messagebox.showerror(TITLE, f"Couldn't read the saved password: {e}", parent=self.root)
        if not password:
            return messagebox.showerror(TITLE, "No saved password for this account. Use Edit to add it.",
                                        parent=self.root)
        self.busy = True
        self.cancel.clear()
        self.go.config(text="Cancel")
        self.jobs.put((dict(acct), password, self.client_path(), restart))

    def worker(self):
        while True:
            acct, password, client, restart = self.jobs.get()
            try:
                result = sign_in_job(acct, password, client, restart, self.cancel, self.say)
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
                    acct, game_open = data
                    self.status.set("Riot Client is already signed in.")
                    question = ("Riot Client is already signed in.\n\n"
                                f"Restart it and sign in as {acct['label'] or acct['username']}?")
                    if game_open:
                        question += "\n\nThis also closes League / VALORANT."
                    if messagebox.askyesno(TITLE, question, parent=self.root):
                        self.sign_in(acct, restart=True)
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
    if getattr(sys, "frozen", False):  # built exe: title bar + taskbar use the exe's own icon
        try:
            root.iconbitmap(default=sys.executable)
        except tk.TclError:
            pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
