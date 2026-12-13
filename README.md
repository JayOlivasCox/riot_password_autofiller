# Riot Autofill

One-click sign-in for all your Riot accounts on Windows. Pick an account and it opens Riot Client and types the username and password for you.

Built with [Claude](https://claude.ai).

## Download

Get `riot_autofill.exe` from the [latest release](https://github.com/JayOlivasCox/riot_password_autofiller/releases/latest) and double-click it. Windows will say "Windows protected your PC" because the exe isn't signed. Click **More info**, then **Run anyway**.

## How to use

1. Click **Add** and enter an account. The name is optional.
2. Double-click an account. Riot Client opens on the sign-in screen and the app types the login for you. Don't touch the keyboard while it types.
3. If Riot Client is already signed in, it asks before restarting it. If League of Legends or VALORANT is open, that closes too.

If it can't find Riot Client, set the path under **Settings > Riot Client location**.

## Where your data goes

- Passwords are saved in Windows Credential Manager, never in a file.
- The account list (names and usernames, no passwords) is saved in `%APPDATA%\RiotAutofill\accounts.json`.
- Nothing is sent over the internet. The app only works with Riot Client on your PC.

## Run from source

Needs Windows and Python 3.10 or newer.

```
pip install -r requirements.txt
pythonw riot_autofill.py
```

To build your own exe:

```
pip install pyinstaller
pyinstaller --onefile --noconsole --name RiotAutofill riot_autofill.py
```

The exe ends up in `dist/`.

## How it works

- Finds Riot Client through `C:\ProgramData\Riot Games\RiotClientInstalls.json`, then the usual install folders.
- Clears "Stay signed in" in Riot Client's `RiotGamesPrivateSettings.yaml` before starting it, so it opens on the sign-in screen instead of the last account.
- Finds the username and password boxes with Windows UI Automation (`comtypes`), and waits until the form has been stable for a moment before typing.
- Types with `SendInput` Unicode key events, so keyboard layout and Caps Lock don't matter. Before every character it checks that Riot Client is still the focused window, and it stops if you click away.
- Closes and restarts Riot Client with `psutil` when a different account is already signed in.
- Does the slow work on a background thread so the Tkinter window stays responsive.

## Troubleshooting

**Nothing gets typed.** Riot Client is probably running as admin. Run Riot Autofill as admin too, since Windows blocks keystrokes from normal apps to admin apps.
