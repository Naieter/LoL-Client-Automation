#!/usr/bin/env python3
"""
LOL Client Tool  –  Role-Based Champion Selection  (Python rebuild)

Uses the LCU (League Client Update) local API to automate champion select.
Detects your assigned role each game and picks from your per-role priority list.

WARNING: Third-party automation tools may violate Riot Games' Terms of Service
and could result in account penalties. Use at your own risk.
"""

import sys, os, json, threading, time, hashlib, subprocess, re as _re, math as _math
import uuid as _uuid
import ctypes, ctypes.wintypes
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from collections import defaultdict

import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk, scrolledtext, messagebox


# ── Auto-install missing dependencies ─────────────────────────────────────────
def _ensure_deps():
    import subprocess
    missing = []
    for pkg in ("requests", "psutil"):
        try:
            __import__(pkg)
        except ImportError:
            missing.append(pkg)
    if missing:
        print(f"Installing: {', '.join(missing)} ...")
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "--quiet"] + missing
        )

_ensure_deps()
import requests, psutil, urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ── Debug log ─────────────────────────────────────────────────────────────────
_DEBUG_LOG = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LOL_Client_TOOL" / "debug.log"

def _dbg(*args):
    try:
        _DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(_DEBUG_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%H:%M:%S')}] " + " ".join(str(a) for a in args) + "\n")
    except Exception:
        pass


_mixer_ready = False
_mixer_lock  = threading.Lock()

def _play_sound(path: str, volume: float = 1.0):
    def _do():
        global _mixer_ready
        try:
            import pygame.mixer
            with _mixer_lock:
                if not _mixer_ready:
                    pygame.mixer.pre_init(44100, -16, 2, 2048)
                    pygame.mixer.init()
                    _mixer_ready = True
            snd = pygame.mixer.Sound(path)
            snd.set_volume(max(0.0, min(1.0, volume)))
            snd.play()
            time.sleep(snd.get_length() + 0.2)
        except Exception as exc:
            _dbg(f"_play_sound: {exc}")
    threading.Thread(target=_do, daemon=True).start()

def _delayed_play(path: str, cancel: threading.Event,
                  delay: float = 30.0, volume: float = 1.0):
    """Play `path` after `delay` seconds unless `cancel` is set first."""
    def _do():
        if cancel.wait(timeout=delay):
            return   # cancelled before timeout
        _play_sound(path, volume)
    threading.Thread(target=_do, daemon=True).start()


# ── Constants ─────────────────────────────────────────────────────────────────
APP_NAME    = "LOL Client Tool  –  Role-Based Pick"
APP_VERSION = "1.34.3"
GITHUB_REPO = "Naieter/LoL-Client-Automation"
CONFIG_DIR  = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "LOL_Client_TOOL"
CONFIG_FILE = CONFIG_DIR / "config.json"
LOG_FILE    = CONFIG_DIR / "lol_tool.log"
DDRAGON_URL  = "https://ddragon.leagueoflegends.com"
READY_SOUND  = r"C:\Users\naiet\Downloads\Neeko_Original_R_0.ogg"

# LCU assignedPosition values
ROLES = ["top", "jungle", "middle", "bottom", "utility"]
ROLE_LABEL = {
    "top":     "Top",
    "jungle":  "Jungle",
    "middle":  "Mid",
    "bottom":  "ADC",
    "utility": "Support",
    "aram":    "ARAM",     # pseudo-role: the ARAM bench-swap / reroll list
}

# ARAM has no positions and no bans. Its priority list lives under
# cfg["roleChampions"]["aram"]["picks"] so the list editor, reorder, remove
# and icon prefetch all work unchanged — it just isn't one of ROLES, so the
# draft pick/ban code never sees it.
ARAM_ROLE      = "aram"

# Team-ranked queues where the enemy roster is visible in champ select, so
# auto-ban can follow the scouting ban suggestions. 710 = "Ranked 5s"
# (RANKED_PREMADE_5x5) — read from the live client 2026-11-20, which also
# showed the enemy team's names in champ select and one-at-a-time bans.
SCOUT_BAN_QUEUES = {710}
MAX_ARAM_ITEMS = 15   # ARAM list cap — bench swaps want a deeper pool than 5

# LCU gameMode → op.gg game_mode. op.gg serves ranked / flex / urf / aram /
# nexus_blitz (verified live); anything else (CLASSIC, PRACTICETOOL, …) gets
# ranked data.
OPGG_GAME_MODE = {"ARAM": "aram", "KIWI": "aram", "URF": "urf", "ARURF": "urf",
                  "NEXUSBLITZ": "nexus_blitz"}

# ARAM variants by LCU gameMode. "KIWI" is ARAM: Mayhem (queue 2400, verified
# live 2026-10-23). Anything on map 12 (Howling Abyss) is ARAM-shaped too, so
# a new variant with an unknown code name is still caught by its map.
ARAM_GAME_MODES = {"ARAM", "KIWI"}
ARAM_MAP_ID     = 12

def _is_aram(game_mode, map_id=0) -> bool:
    try:
        on_abyss = int(map_id or 0) == ARAM_MAP_ID
    except (TypeError, ValueError):
        on_abyss = False
    return str(game_mode or "").upper() in ARAM_GAME_MODES or on_abyss

def _opgg_mode(game_mode) -> str:
    return OPGG_GAME_MODE.get(str(game_mode or "").upper(), "ranked")

MAX_PRIORITY_ITEMS = 5   # pick/ban priority list cap; a cross-list drop that
                         # pushes a list past this bumps its 6th champion

# Champions allowed to appear more than once on a single team. These are never
# treated as "taken" when an ally already has one, and stay pickable/lockable no
# matter what — champion -3 is the only such champion.
DUP_ALLOWED_CHAMPS = frozenset({-3})

# Summoner-spell IDs:  Flash=4 Teleport=12 Smite=11 Ignite=14 Heal=7 Exhaust=3
# Fallback spell pairs used only when no meta data is available for the champ.
ROLE_SPELLS = {
    "top":     (4, 12),   # Flash + Teleport
    "jungle":  (4, 11),   # Flash + Smite
    "middle":  (4, 14),   # Flash + Ignite
    "bottom":  (4, 7),    # Flash + Heal
    "utility": (4, 14),   # Flash + Ignite
    "aram":    (4, 32),   # Flash + Mark (ARAM's snowball)
}

# LCU assignedPosition → op.gg position enum
OPGG_POSITION = {
    "top": "top", "jungle": "jungle", "middle": "mid",
    "bottom": "adc", "utility": "support",
}

# webRegion → a regional Riot host used to estimate ping (TCP RTT to :443)
REGION_HOST = {
    "na":   "na1.api.riotgames.com",   "euw":  "euw1.api.riotgames.com",
    "eune": "eun1.api.riotgames.com",  "eun":  "eun1.api.riotgames.com",
    "kr":   "kr.api.riotgames.com",    "br":   "br1.api.riotgames.com",
    "lan":  "la1.api.riotgames.com",   "las":  "la2.api.riotgames.com",
    "oce":  "oc1.api.riotgames.com",   "tr":   "tr1.api.riotgames.com",
    "ru":   "ru.api.riotgames.com",    "jp":   "jp1.api.riotgames.com",
}
DEFAULT_PING_HOST = "na1.api.riotgames.com"

META_BANS = {
    "top":     ["Darius", "Camille", "Fiora", "Renekton", "Garen"],
    "jungle":  ["Lee Sin", "Hecarim", "Nocturne", "Vi", "Briar"],
    "middle":  ["LeBlanc", "Fizz", "Zed", "Syndra", "Ahri"],
    "bottom":  ["Caitlyn", "Jinx", "Jhin", "Kai'Sa", "Miss Fortune"],
    "utility": ["Blitzcrank", "Thresh", "Nautilus", "Pyke", "Leona"],
}

DEFAULT_CONFIG = {
    "autoAccept":   True,
    "autoPick":     True,
    "autoPrePick":  True,
    "autoBan":      True,
    "autoRunes":    True,    # import the meta rune page on lock
    "autoSpells":   True,    # import the meta summoner spells on lock
    "autoItems":    True,    # import an op.gg item set once the pick is locked
    "pickDelay":    3000,    # lock this many ms before the pick phase ends
    "banDelay":     8000,    # ban this many ms before the ban phase ends
    "prePickDelay": 500,
    "acceptDelay":  0,       # wait before auto-accepting a found match (ms)
    "readyUpEnabled":  True,  # enable/disable the party ready-up feature
    "overlayRelX": None,       # saved overlay X offset from LCU left edge (None = auto)
    "overlayRelY": None,       # saved overlay Y offset from LCU top edge  (None = auto)
    "overlayPosVersion": "",   # version when position was saved; mismatch clears it
    "relayUrl":     "",      # ready-up relay server, e.g. http://192.168.1.50:8777
    "localApiPort": 0,      # Stream Deck REST API port (0 = disabled by default)
    "autoAcceptInvites": False, # auto-accept lobby invites from friends
    "inviteWhitelist":   [],    # restrict to these summoner names; empty = all friends
    "permaBans":    [],      # champion ids always banned first, regardless of role
    "autoAramSwap":   True,  # ARAM: swap with a higher-priority bench champion
    "autoAramReroll": True,  # ARAM: reroll when nothing listed is in hand or on the bench
    "buildOverlayKey":      "Ctrl+Z",  # global hotkey toggling the build-path overlay
    "buildOverlayX":        None,      # saved build overlay screen position (None = default)
    "buildOverlayY":        None,
    "buildOverlayAutoShow": False,     # pop the build overlay up when the game starts
    "goldDiffEnabled": True,   # in game: spent gold vs lane opponents while the key is held
    "fixShopItemSets": True,   # clear League's saved shop size (cuts off the Item Sets tab)
    "shopOpenItemSets": True,  # open the in-game shop on the Item Sets tab (the tool's set)
    "goldDiffKey":     "Tab",  # League's scoreboard key
    "goldDiffBoards":  {},     # "WxH" window → [divider x, first-row top, row height]
    "goldDiffSize":    1.0,    # panel size multiplier
    "autoBanScouting": True,   # Ranked 5s: ban from the scouting suggestions first
    "spellKeyD": 0,   # summoner spell id that always goes on D when imported (0 = any)
    "spellKeyF": 0,   # summoner spell id that always goes on F when imported (0 = any)
    "roleChampions": {role: {"picks": [], "bans": []}
                      for role in ROLES + [ARAM_ROLE]},
}


# ── Config helpers ────────────────────────────────────────────────────────────
def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
            # Fill in any missing keys from DEFAULT_CONFIG
            for k, v in DEFAULT_CONFIG.items():
                if k not in cfg:
                    cfg[k] = v
            for role in ROLES + [ARAM_ROLE]:
                cfg.setdefault("roleChampions", {})
                if role not in cfg["roleChampions"]:
                    cfg["roleChampions"][role] = {"picks": [], "bans": []}
            # Clear saved overlay position on version change so the auto-
            # placement formula re-runs after an update.
            if cfg.get("overlayPosVersion") != APP_VERSION:
                cfg["overlayRelX"] = None
                cfg["overlayRelY"] = None
                cfg["overlayPosVersion"] = APP_VERSION
            return cfg
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_CONFIG))   # deep copy of defaults


def save_config(cfg: dict):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


# ── Auto-update ───────────────────────────────────────────────────────────────
def _ver(v: str):
    try:
        return tuple(int(x) for x in v.strip().lstrip("v").split("."))
    except Exception:
        return (0,)


def _client_asset_url(assets: list):
    """Pick the client exe from a release's assets — never the relay exe, even
    though both are .exe (otherwise the client could update itself to the relay)."""
    for a in assets:
        if a.get("name", "").lower() == "lol_client_tool.exe":
            return a["browser_download_url"]
    for a in assets:
        n = a.get("name", "").lower()
        if n.endswith(".exe") and "relay" not in n:
            return a["browser_download_url"]
    return None


_GENERIC_HEADS = {"the problem", "the fix", "the cause", "why", "how it works",
                  "what changed", "changes", "details", "notes", "fixes"}


def _release_highlights(rel: dict, max_points: int = 4):
    """A GitHub release → (title, [highlights]). The title is the release
    name without its "vX.Y.Z —" prefix (else the body's opening bold line);
    highlights are the body's bold section headings, or its first bullets
    when it has fewer than two headings."""
    name = (rel.get("name") or "").strip()
    title = _re.sub(r"^v?\d+(?:\.\d+)*\s*[—–-]?\s*", "", name).strip()
    body = (rel.get("body") or "").replace("\r\n", "\n").strip()
    lines = [ln.strip() for ln in body.split("\n") if ln.strip()]
    heads = [m.group(1).strip() for ln in lines
             for m in [_re.fullmatch(r"\*\*(.+?)\*\*:?", ln)] if m]
    if lines and heads and lines[0] == f"**{heads[0]}**":
        first = heads.pop(0)                    # the body's headline
        title = title or first
    # Headings like "The problem" / "The fix" say nothing on their own.
    heads = [h for h in heads if h.lower().rstrip(":") not in _GENERIC_HEADS]
    if len(heads) >= 2:
        points = heads
    else:
        points = []
        for ln in lines:
            if ln.startswith(("- ", "* ", "• ")):
                txt = _re.sub(r"\*\*|`", "", ln[2:]).strip()
                points.append(txt if len(txt) <= 90 else txt[:87].rstrip() + "…")
        points = points[:2]                     # full sentences: keep it short
    return title, points[:max_points]


_FIX_WORDS = _re.compile(
    r"\b(fix|fixed|fixes|bug|bugs|bugfix|crash\w*|errors?|broken|"
    r"cut[- ]off|no longer fails?)\b", _re.I)


def _is_fix(text: str) -> bool:
    """Does this release title / highlight describe a fix, not a feature?"""
    return bool(_FIX_WORDS.search(text or ""))


def _update_summary(releases: list, current: str = None, max_releases: int = 4):
    """Releases newer than `current` (default: this version; newest first, no
    drafts or pre-releases) and the "What's new" text for the update prompt."""
    current = current or APP_VERSION
    newer = sorted(
        (r for r in releases or []
         if _ver(r.get("tag_name", "")) > _ver(current)
         and not r.get("draft") and not r.get("prerelease")),
        key=lambda r: _ver(r.get("tag_name", "")), reverse=True)
    # New features are what people want to read about: when any update brings
    # one, fix-only releases and fix items are left out (one "Plus fixes" line
    # says so). Fixes are listed only when there is nothing new to show.
    entries = []
    for r in newer:
        title, points = _release_highlights(r)
        feats = [pt for pt in points if not _is_fix(pt)]
        is_feature = not _is_fix(title) and (feats or not points)
        entries.append((r.get("tag_name", "").lstrip("v"), title, points,
                        feats, is_feature))
    have_features = any(e[4] for e in entries)
    shown, hid_fixes = [], False
    for v, title, points, feats, is_feature in entries:
        if have_features:
            if not is_feature:
                hid_fixes = True
                continue
            hid_fixes = hid_fixes or len(feats) < len(points)
            points = feats
        shown.append((v, title, points))
    out = []
    for v, title, points in shown[:max_releases]:
        out.append(f"v{v} — {title}" if title else f"v{v}")
        out += [f"    • {pt}" for pt in points]
    if len(shown) > max_releases:
        n = len(shown) - max_releases
        out.append(f"…and {n} older update{'s' if n != 1 else ''}.")
    if hid_fixes:
        out.append("Plus fixes — see the release notes.")
    return newer, "\n".join(out)


def _notes_url(newer: list) -> str:
    """Release notes on GitHub: the release's own page when there's one new
    version, the releases list when you'd skip several."""
    if len(newer) == 1 and newer[0].get("html_url"):
        return newer[0]["html_url"]
    return f"https://github.com/{GITHUB_REPO}/releases"


def _fetch_update(timeout: float = 10):
    """Ask GitHub for releases newer than this one. Returns (HTTP status,
    tag, exe url, "What's new" text, release-notes link); tag is "" when up
    to date."""
    r = requests.get(
        f"https://api.github.com/repos/{GITHUB_REPO}/releases",
        params={"per_page": 30}, timeout=timeout,
        headers={"Accept": "application/vnd.github+json"},
    )
    if r.status_code != 200:
        return r.status_code, "", None, "", ""
    newer, notes = _update_summary(r.json())
    link = _notes_url(newer) if newer else ""
    for rel in newer:                           # newest one that has the exe
        url = _client_asset_url(rel.get("assets", []))
        if url:
            return 200, rel.get("tag_name", ""), url, notes, link
    return 200, (newer[0].get("tag_name", "") if newer else ""), None, notes, link


def _update_check(root, log_fn):
    try:
        status, tag, dl_url, notes, link = _fetch_update()
        if status != 200 or not tag or not dl_url:
            return
        root.after(0, lambda: _update_prompt(root, tag, dl_url, log_fn, notes, link))
    except Exception:
        pass


def _notes_rows(notes: str):
    """The "What's new" text → [(kind, text)]: "version" lines, "point"
    bullets and "more" (the "…and N older updates" line)."""
    rows = []
    for ln in (notes or "").split("\n"):
        st = ln.strip()
        if not st:
            continue
        if st.startswith("•"):
            rows.append(("point", st.lstrip("• ").strip()))
        elif _re.match(r"v\d", st):
            rows.append(("version", st))
        else:                                   # "…and N older", "Plus fixes"
            rows.append(("more", st))
    return rows


def _draw_emblem(cv, size):
    """The tool's hextech emblem (nested gold diamonds, teal core) on a canvas
    `size` px square — the same mark as the main window's header."""
    k = size / 56.0
    c = size / 2.0
    def dia(r):
        return (c, c - r * k, c + r * k, c, c, c + r * k, c - r * k, c)
    cv.create_polygon(*dia(24), outline=GOLD, fill="", width=2)
    cv.create_polygon(*dia(16), outline=EDGE_GOLD, fill="", width=1)
    cv.create_polygon(*dia(8), outline=GOLD, fill=TEAL)


def _ask_update(root, heading: str, notes: str, link: str,
                failed: str = "") -> bool:
    """The update dialog, drawn like the tool itself: header with the emblem,
    "What's new" card, a link to the release notes on GitHub, and gold
    buttons. Returns True for Update. (A message box can't hold a link.)"""
    import webbrowser
    win = tk.Toplevel(root)
    win.title("LOL Client Tool  –  Update available")
    win.configure(bg=DARK)
    win.resizable(False, False)
    # Tied to the main window only while it's on screen: a transient of a
    # withdrawn window (the tool sitting in the tray) is hidden too, so the
    # prompt would never appear.
    shown = False
    try:
        shown = bool(root.winfo_viewable())
    except Exception:
        pass
    answer = {"yes": False}

    # ── header: emblem · LOL CLIENT TOOL · UPDATE AVAILABLE, gold double rule
    hdr = tk.Frame(win, bg=HEADER)
    hdr.pack(fill="x")
    logo = tk.Canvas(hdr, width=40, height=40, bg=HEADER, highlightthickness=0, bd=0)
    logo.pack(side="left", padx=(18, 10), pady=8)
    _draw_emblem(logo, 40)
    tk.Label(hdr, text="LOL CLIENT TOOL", bg=HEADER, fg=TEXT_BRIGHT,
             font=("Segoe UI", 14, "bold")).pack(side="left")
    tk.Label(hdr, text="UPDATE AVAILABLE", bg=HEADER, fg=GOLD,
             font=FONT_BTN).pack(side="left", padx=(12, 22), pady=(4, 0))
    tk.Frame(win, bg=GOLD, height=1).pack(fill="x")
    tk.Frame(win, bg=EDGE_GOLD, height=1).pack(fill="x")

    body = tk.Frame(win, bg=DARK, padx=24, pady=16)
    body.pack(fill="both")
    tk.Label(body, text=heading, bg=DARK, fg=TEXT_BRIGHT, font=FONT_TITLE,
             justify="left", anchor="w").pack(anchor="w", pady=(0, 14))
    if failed:
        tk.Label(body, text="The last update couldn't replace the program file "
                            f"({failed}), so the old version reopened. It will try "
                            "again. If it keeps failing, close OneDrive or your "
                            "antivirus for a minute, or download the new version "
                            "from the release notes link.",
                 bg=DARK, fg=GOLD, font=FONT_SMALL, justify="left", anchor="w",
                 wraplength=560).pack(anchor="w", pady=(0, 12))

    rows = _notes_rows(notes)
    if rows:
        # section header, as on the tool's pages: gold diamond, label, rule
        sec = tk.Frame(body, bg=DARK)
        sec.pack(fill="x", pady=(0, 8))
        d = tk.Canvas(sec, width=10, height=10, bg=DARK, highlightthickness=0, bd=0)
        d.create_polygon(5, 0, 10, 5, 5, 10, 0, 5, fill=GOLD, outline=GOLD)
        d.pack(side="left", padx=(0, 8), pady=(2, 0))
        tk.Label(sec, text="WHAT'S NEW", bg=DARK, fg=GOLD,
                 font=FONT_SECTION).pack(side="left")
        tk.Frame(sec, bg=EDGE_GOLD, height=1).pack(side="left", fill="x",
                                                   expand=True, padx=(12, 0))
        card = tk.Frame(body, bg=CARD, highlightthickness=1,
                        highlightbackground=CARD_BORDER, padx=16, pady=12)
        card.pack(fill="x")
        first = True
        for kind, text in rows:
            if kind == "version":
                tk.Label(card, text=text, bg=CARD, fg=TEXT_BRIGHT,
                         font=("Segoe UI", 10, "bold"), justify="left",
                         anchor="w", wraplength=540).pack(
                             anchor="w", pady=(0 if first else 8, 2))
            elif kind == "point":
                line = tk.Frame(card, bg=CARD)
                line.pack(anchor="w", fill="x")
                tk.Label(line, text="◆", bg=CARD, fg=GOLD,
                         font=("Segoe UI", 7)).pack(side="left", anchor="n",
                                                    padx=(4, 8), pady=(3, 0))
                tk.Label(line, text=text, bg=CARD, fg=TEXT, font=FONT_SMALL,
                         justify="left", anchor="w", wraplength=500).pack(
                             side="left", anchor="w")
            else:
                tk.Label(card, text=text, bg=CARD, fg=MUTED, font=FONT_SMALL,
                         anchor="w").pack(anchor="w", pady=(8, 0))
            first = False

    if link:
        a = tk.Label(body, text="Read the full release notes on GitHub  ↗",
                     bg=DARK, fg=TEAL, font=FONT_LABEL + ("underline",),
                     cursor="hand2", anchor="w")
        a.pack(anchor="w", pady=(12, 0))
        a.bind("<Button-1>", lambda _e: webbrowser.open(link))

    tk.Label(body, text="Update now closes LOL Client Tool, installs the new "
                        "version and opens the tool again in a few seconds. "
                        "Only the tool restarts — not your computer.",
             bg=DARK, fg=MUTED, font=FONT_SMALL, justify="left", anchor="w",
             wraplength=560).pack(anchor="w", pady=(14, 0))

    def _close(yes):
        answer["yes"] = yes
        win.destroy()
    # Plain buttons, ordinary wording: this is a decision, not decoration.
    row = tk.Frame(body, bg=DARK)
    row.pack(anchor="e", pady=(16, 0))
    later = tk.Button(row, text="Not now", command=lambda: _close(False),
                      bg=PANEL, fg=TEXT, activebackground=NAV_ACTIVE,
                      activeforeground=TEXT, relief="flat", bd=0, cursor="hand2",
                      font=FONT_LABEL, padx=18, pady=6, highlightthickness=1,
                      highlightbackground=TRACK_OFF)
    later.pack(side="left", padx=(0, 10))
    go = tk.Button(row, text="Update now", command=lambda: _close(True),
                   bg=GOLD, fg=DARKER, activebackground=BRIGHT_GOLD,
                   activeforeground=DARKER, relief="flat", bd=0, cursor="hand2",
                   font=("Segoe UI", 10, "bold"), padx=18, pady=6)
    go.pack(side="left")

    win.protocol("WM_DELETE_WINDOW", lambda: _close(False))
    win.bind("<Escape>", lambda _e: _close(False))
    win.bind("<Return>", lambda _e: _close(True))
    try:
        if shown:
            win.transient(root)
            win.grab_set()
        win.update_idletasks()             # centre on the screen
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        win.geometry(f"+{max(0, (win.winfo_screenwidth() - w) // 2)}"
                     f"+{max(0, (win.winfo_screenheight() - h) // 3)}")
        win.lift()
    except Exception:
        pass
    win.wait_window()
    return answer["yes"]


def _update_prompt(root, tag: str, dl_url: str, log_fn, notes: str = "",
                   link: str = ""):
    failed = _last_update_failure()
    if failed:
        log_fn(f"[update] The last update couldn't replace the program file "
               f"({failed}). Log: {_update_paths(Path(sys.executable))['log']}")
    if _ask_update(
        root,
        f"v{tag.lstrip('v')} is available  (you have v{APP_VERSION}).",
        notes, link, failed,
    ):
        threading.Thread(target=_do_update, args=(dl_url, log_fn, root),
                         daemon=True).start()


def _update_paths(exe: Path) -> dict:
    """Where an update keeps its files. The download and the swap script live
    in the tool's own data folder (never next to the exe: that's often the
    OneDrive Desktop, which grabs a new 44 MB file to sync it right when it
    has to be renamed). The log stays there after the update, for diagnosis."""
    d = CONFIG_DIR / "update"
    return {"dir": d,
            "new": d / "LOL_Client_Tool_new.exe",
            "bat": d / "lol_update.bat",
            "log": CONFIG_DIR / "lol_update_log.txt",
            "fail": CONFIG_DIR / "update_failed.txt",
            "bak": exe.with_name(exe.name + ".bak")}


def _update_script(exe: Path, new: Path, log: Path, fail: Path, pids, size: int,
                   settle: int = 5, tries: int = 60, retry_wait: int = 2,
                   launch: bool = True) -> str:
    """The batch file that swaps in the new exe once this copy has exited.
    - Uses the exe's real file name (it may not be LOL_Client_Tool.exe).
    - UTF-8 with code page 65001, so any character in the path works.
    - Waits for every pid given (the onefile exe runs as two processes).
    - Renames the old exe to .bak, copies the new one in, checks its size,
      and puts the old one back if anything fails; retries for ~2 minutes.
    - A swap that never succeeds leaves `fail` (a copy of the log) so the
      tool can say so, then reopens the old version.
    Delays use `ping`: `timeout` needs a console and fails silently here."""
    name = exe.name
    L = ["@echo off",
         "chcp 65001 >nul",
         "setlocal enableextensions enabledelayedexpansion",
         f'set "EXE={exe}"',
         f'set "NEW={new}"',
         f'set "BAK={exe.with_name(name + ".bak")}"',
         f'set "LOG={log}"',
         f'set "FAIL={fail}"',
         'echo === update started %date% %time% === > "%LOG%"',
         'echo exe: %EXE% >> "%LOG%"']
    for pid in pids:
        L += ["set /a waited=0",
              f":wait_{pid}",
              f'tasklist /fi "PID eq {pid}" 2>nul | find " {pid} " >nul',
              "if not errorlevel 1 if !waited! lss 60 (",
              "  set /a waited+=1",
              "  ping -n 2 127.0.0.1 >nul",
              f"  goto wait_{pid}",
              ")"]
    L += ['echo tool closed >> "%LOG%"',
          f"ping -n {int(settle) + 1} 127.0.0.1 >nul",
          "set /a tries=0",
          ":swap",
          'del /f "%BAK%" 2>nul',
          f'ren "%EXE%" "{name}.bak" 2>>"%LOG%"',
          'if not exist "%EXE%" (',
          '  copy /y /b "%NEW%" "%EXE%" >nul 2>>"%LOG%"',
          '  set "SZ=0"',
          '  for %%A in ("%EXE%") do set "SZ=%%~zA"',
          f'  if "!SZ!"=="{int(size)}" (',
          '    echo swap ok >> "%LOG%"',
          '    del /f "%NEW%" 2>nul',
          '    del /f "%BAK%" 2>nul',
          '    del /f "%FAIL%" 2>nul',
          '    goto launch',
          '  )',
          '  echo copy failed, size !SZ! >> "%LOG%"',
          '  del /f "%EXE%" 2>nul',
          f'  ren "%BAK%" "{name}" 2>>"%LOG%"',
          ')',
          "set /a tries+=1",
          'echo swap retry !tries! >> "%LOG%"',
          f"if !tries! lss {int(tries)} (",
          f"  ping -n {int(retry_wait) + 1} 127.0.0.1 >nul",
          "  goto swap",
          ")",
          'echo swap FAILED - reopening the old version >> "%LOG%"',
          'copy /y "%LOG%" "%FAIL%" >nul',
          ":launch",
          "ping -n 2 127.0.0.1 >nul",
          'echo launching >> "%LOG%"']
    # Relaunch via explorer so the new GUI process gets a clean interactive
    # context (like a double-click); `start` from a windowless cmd gave the
    # onefile a broken context and it failed to load its bundled python DLL.
    if launch:
        L.append('explorer.exe "%EXE%"')
    L += ['echo done >> "%LOG%"',
          'del "%~f0"']
    return "\r\n".join(L) + "\r\n"


def _last_update_failure() -> str:
    """If the last update couldn't replace the exe, a short reason (the
    log's last error lines), else ""."""
    try:
        f = _update_paths(Path(sys.executable))["fail"]
        if not f.exists():
            return ""
        lines = [ln.strip() for ln in f.read_text("utf-8", "replace").splitlines()
                 if ln.strip() and not ln.startswith(("echo", "==="))
                 and "swap retry" not in ln]
        why = [ln for ln in lines if ln not in ("tool closed", "launching", "done")
               and not ln.startswith(("exe:", "swap FAILED"))]
        return (why[-1] if why else "the file stayed locked")[:160]
    except Exception:
        return ""


def _do_update(dl_url: str, log_fn, root):
    if not getattr(sys, "frozen", False):
        log_fn("[update] Auto-update only works in the packaged exe.")
        return
    exe = Path(sys.executable)
    P = _update_paths(exe)
    tmp, bat = P["new"], P["bat"]
    try:
        P["dir"].mkdir(parents=True, exist_ok=True)
        log_fn("[update] Downloading new version…")
        resp = requests.get(dl_url, stream=True, timeout=120)
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0))
        done  = 0
        with open(tmp, "wb") as f:
            for chunk in resp.iter_content(65536):
                f.write(chunk)
                done += len(chunk)
                if total:
                    log_fn(f"[update] Downloading… {done * 100 // total}%")
        # Guard against a truncated or wrong download swapping in a broken exe.
        if total and done != total:
            log_fn(f"[update] Download incomplete ({done}/{total} bytes) — aborting.")
            tmp.unlink(missing_ok=True)
            return
        with open(tmp, "rb") as f:
            if f.read(2) != b"MZ":
                log_fn("[update] The download isn't a Windows program — aborting.")
                tmp.unlink(missing_ok=True)
                return
        size = tmp.stat().st_size
        # The onefile exe runs as two processes (a small launcher and the
        # program); the exe stays locked until both have exited.
        pids = [os.getpid()]
        try:
            par = psutil.Process(os.getpid()).parent()
            if par and Path(par.exe()).resolve() == exe.resolve():
                pids.append(par.pid)
        except Exception:
            pass
        bat.write_bytes(_update_script(exe, tmp, P["log"], P["fail"], pids,
                                       size).encode("utf-8"))
        log_fn("[update] Download complete — restarting LOL Client Tool…")
        import subprocess as _sp
        # CREATE_NO_WINDOW keeps a (hidden) console so console tools behave, with
        # no visible window. Not DETACHED_PROCESS (that removes the console).
        _sp.Popen(
            ["cmd", "/c", str(bat)],
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        # Give the batch a moment to start, then hard-exit so the running exe is
        # unlocked (root.destroy alone can leave the frozen process alive, which
        # blocks the file swap).
        time.sleep(0.7)
        os._exit(0)
    except Exception as e:
        log_fn(f"[update] Failed: {e}")
        if tmp.exists():
            tmp.unlink(missing_ok=True)


# ── op.gg build data (champion analysis) ────────────────────────────────────────
# Summoner-spell id → display name (Summoner's Rift relevant set).
SUMMONER_SPELLS = {
    1: "Cleanse", 3: "Exhaust", 4: "Flash", 6: "Ghost", 7: "Heal",
    11: "Smite", 12: "Teleport", 13: "Clarity", 14: "Ignite", 21: "Barrier",
    32: "Snowball", 39: "Snowball",
}

def _spell_name(sid):
    return SUMMONER_SPELLS.get(int(sid), f"Spell {sid}")


# Spells offered for the D / F key preference, in the order players think of them.
SPELL_KEY_CHOICES = [(4, "Flash"), (6, "Ghost"), (7, "Heal"), (21, "Barrier"),
                     (3, "Exhaust"), (14, "Ignite"), (12, "Teleport"),
                     (11, "Smite"), (1, "Cleanse"), (13, "Clarity"), (32, "Mark")]
# Mark/Snowball has two ids (ARAM vs. other modes); pin either, match both.
_SPELL_SAME = {39: 32}


def _order_spells(spells, cfg=None) -> list:
    """Put an imported spell pair in [D, F] order per the user's key setting
    (cfg spellKeyD / spellKeyF). Only reorders — the pair itself is never
    changed: pin Flash to F and a Ghost + Heal build stays Ghost + Heal.
    In the LCU, spell1Id is the D key and spell2Id is the F key."""
    pair = []
    for x in list(spells or [])[:2]:
        try:
            pair.append(int(x))
        except (TypeError, ValueError):
            return list(spells or [])[:2]
    if len(pair) < 2:
        return pair
    cfg = cfg or {}

    def pin(key):
        try:
            v = int(cfg.get(key) or 0)
        except (TypeError, ValueError):
            return 0
        return _SPELL_SAME.get(v, v)

    key_d, key_f = pin("spellKeyD"), pin("spellKeyF")
    a, b = pair
    na, nb = _SPELL_SAME.get(a, a), _SPELL_SAME.get(b, b)
    if key_f and na == key_f and nb != key_f:
        a, b = b, a          # the F spell is sitting on D
    elif key_d and nb == key_d and na != key_d:
        a, b = b, a          # the D spell is sitting on F
    return [a, b]

# Summoner-spell id → DDragon icon image name (…/img/spell/<name>.png).
SPELL_IMG = {
    1:  "SummonerBoost",    3:  "SummonerExhaust",  4:  "SummonerFlash",
    6:  "SummonerHaste",    7:  "SummonerHeal",     11: "SummonerSmite",
    12: "SummonerTeleport", 13: "SummonerMana",     14: "SummonerDot",
    21: "SummonerBarrier",  32: "SummonerSnowball", 39: "SummonerSnowball",
}

OPGG_URL         = "https://mcp-api.op.gg/mcp"
OPGG_RETRY_DELAY = 15   # seconds to wait before the single retry of a failed lookup


class _OpggError(Exception):
    """op.gg answered, but with an error. `retriable` is False for validation
    errors (a malformed request fails identically the second time)."""
    def __init__(self, msg, retriable=True):
        super().__init__(msg)
        self.retriable = retriable


def _opgg_retry_msg(exc) -> str:
    return (f"op.gg lookup failed ({type(exc).__name__}: {str(exc)[:80]}) — "
            f"retrying once in {OPGG_RETRY_DELAY} s.")


def _opgg_post(body: dict, timeout: float = 15, on_retry=None) -> str:
    """POST one op.gg MCP request and return the reply text. A failure — no
    connection, timeout, HTTP error, or a malformed / error reply — is retried
    ONCE after OPGG_RETRY_DELAY seconds; if the second attempt fails too, the
    exception propagates to the caller as before. A JSON-RPC validation error
    (-32600) is deterministic, so it is not retried.

    Blocks for the delay, so call it from a worker thread — every caller is
    one. `on_retry(exc)` runs before the wait (log line / status text)."""
    for attempt in (1, 2):
        try:
            r = requests.post(OPGG_URL, json=body, timeout=timeout,
                              headers={"Accept": "application/json, text/event-stream"})
            r.raise_for_status()
            j = r.json()
            err = j.get("error") if isinstance(j, dict) else None
            if err:
                code = err.get("code") if isinstance(err, dict) else None
                raise _OpggError(str(err)[:160], retriable=(code != -32600))
            return j["result"]["content"][0]["text"]
        except Exception as exc:
            if attempt == 2 or not getattr(exc, "retriable", True):
                raise
            _dbg(f"[opgg] attempt 1 failed: {exc!r} — retrying in {OPGG_RETRY_DELAY}s")
            if on_retry:
                try:
                    on_retry(exc)
                except Exception:
                    pass
            time.sleep(OPGG_RETRY_DELAY)


def _parse_opgg_record(text: str):
    """Parse op.gg's MCP 'class-schema + positional record' payload into nested
    dicts. The header lines ('class Name: f1,f2,...') define each record type's
    field order; the trailing expression is a nested Name(arg, arg, ...) tree
    where lists are [..] and scalars are strings/ints/floats. Records map to
    {field: value} using the schema. Returns the top record dict, or None."""
    schema = {}
    for line in text.splitlines():
        m = _re.match(r'class (\w+):\s*(.+)$', line.strip())
        if m:
            schema[m.group(1)] = [f.strip() for f in m.group(2).split(',')]
    expr = None
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s and not s.startswith('class ') and '(' in s:
            expr = s
            break
    if not expr:
        return None
    s, n, i = expr, len(expr), 0

    def ws():
        nonlocal i
        while i < n and s[i] in ' \t':
            i += 1

    def pval():
        nonlocal i
        ws()
        c = s[i]
        if c == '"':
            return pstr()
        if c == '[':
            return plist()
        if c.isalpha() or c == '_':
            j = i
            while i < n and (s[i].isalnum() or s[i] == '_'):
                i += 1
            name = s[j:i]
            ws()
            if i < n and s[i] == '(':
                args = pargs()
                fields = schema.get(name)
                if fields and len(fields) == len(args):
                    return dict(zip(fields, args))
                return {'_class': name, '_args': args}
            return {'null': None, 'true': True, 'false': False}.get(name, name)
        return pnum()

    def pstr():
        nonlocal i
        i += 1
        buf = []
        while i < n and s[i] != '"':
            if s[i] == '\\' and i + 1 < n:
                i += 1
            buf.append(s[i])
            i += 1
        i += 1
        return ''.join(buf)

    def pnum():
        nonlocal i
        j = i
        while i < n and s[i] in '-+.0123456789eE':
            i += 1
        t = s[j:i]
        try:
            return int(t) if ('.' not in t and 'e' not in t.lower()) else float(t)
        except ValueError:
            return t

    def plist():
        nonlocal i
        i += 1
        out = []
        ws()
        while i < n and s[i] != ']':
            out.append(pval())
            ws()
            if i < n and s[i] == ',':
                i += 1
                ws()
        i += 1
        return out

    def pargs():
        nonlocal i
        i += 1
        out = []
        ws()
        while i < n and s[i] != ')':
            out.append(pval())
            ws()
            if i < n and s[i] == ',':
                i += 1
                ws()
        i += 1
        return out

    try:
        return pval()
    except Exception:
        return None


def _build_summary_lines(data) -> list:
    """Plain-text rows [(label, text), …] of a build dict from App._fetch_build —
    the build overlay's text form and what the log prints. [] when there's
    nothing to show (no data, or an op.gg error)."""
    if not data or data.get("error"):
        return []
    rows = []
    if data.get("starter"):
        rows.append(("Start", ", ".join(data["starter"])))
    if data.get("core"):
        rows.append(("Core", " › ".join(data["core"])))
    if data.get("boots"):
        rows.append(("Boots", ", ".join(data["boots"])))
    if data.get("situational"):
        rows.append(("Later", ", ".join(data["situational"])))
    maxo  = data.get("max_order") or []
    order = data.get("skill_order") or []
    if maxo or order:
        txt = " › ".join(maxo)
        if order:
            txt += ("   " if txt else "") + "(start " + " ".join(order[:3]) + ")"
        rows.append(("Skills", txt))
    if data.get("spells"):
        rows.append(("Spells", " + ".join(data["spells"])))
    prim  = data.get("rune_primary") or []
    pages = " + ".join(p for p in (data.get("rune_primary_page", ""),
                                   data.get("rune_secondary_page", "")) if p)
    if prim or pages:
        rows.append(("Runes", (prim[0] if prim else "")
                     + (("  ·  " if prim else "") + pages if pages else "")))
    return rows


# ── op.gg Auto-fill: champion mastery when ranked data runs short ────────────
AUTOFILL_WANT     = 3      # every role ends up with at least this many picks
AUTOFILL_RANKED   = 5      # most picks taken from ranked stats
AUTOFILL_ROLE_MIN = 0.20   # a mastery champion fits a role played there ≥20% of the time


def _autofill_role_picks(ranked, role_rates, mastery, want=AUTOFILL_WANT,
                         max_ranked=AUTOFILL_RANKED, min_rate=AUTOFILL_ROLE_MIN):
    """Picks per role: your ranked champions first (best first), then — when a
    role has fewer than `want` — your highest-mastery champions that are
    played in that role, until it has `want`.

    ranked     {role: [champion id, …]} best first, from your ranked stats
    role_rates {champion id: {role: share of its games in that role}} — op.gg's
               lane meta, plus 1.0 for any role you played it in recently
    mastery    {champion id: mastery points}
    Returns {role: (ids, ids added from mastery)} for every role in ROLES."""
    out = {}
    by_points = sorted((c for c, p in (mastery or {}).items() if p and p > 0),
                       key=lambda c: (-mastery[c], c))
    for role in ROLES:
        ids = []
        for cid in (ranked or {}).get(role, []):
            if cid not in ids:
                ids.append(cid)
            if len(ids) >= max_ranked:
                break
        added = []
        if len(ids) < want:
            for cid in by_points:
                if len(ids) >= want:
                    break
                rates = (role_rates or {}).get(cid) or {}
                fits = rates.get(role, 0.0) >= min_rate or (
                    rates and max(rates, key=rates.get) == role)
                if cid in ids or not fits:
                    continue
                ids.append(cid)
                added.append(cid)
        out[role] = (ids, added)
    return out


# ── Shop fix: League's saved shop size cuts off the Item Sets tab ────────────
# A resized shop is saved as [HUD] ShopScale (+ ItemShopResize*/ItemShopPrev*,
# remembered at the resolution it was resized at). With those set, the shop's
# Item Sets tab draws its rows clipped on the left and scrolled to the bottom,
# and clicks land off target — on every PC, since the values sync to the Riot
# account. Removing them (League then uses its default shop size) fixed it
# (2026-12-22). The shop's position ([ItemShop] NativeOffsetX/Y) is left alone.
SHOP_SIZE_KEYS = ("ShopScale", "ItemShopResizeWidth", "ItemShopResizeHeight",
                  "ItemShopPrevX", "ItemShopPrevY",
                  "ItemShopPrevResizeWidth", "ItemShopPrevResizeHeight")
# Client up, no game running. The client puts the old size back from the
# account during each game (seen 2026-12-22: ShopScale returned ~20 s after
# launch, too late for that game), so it is cleared again before every game,
# right up to champ select.
SHOP_FIX_PHASES = ("None", "Lobby", "Matchmaking", "ReadyCheck", "ChampSelect")


def _shop_fix_persisted(data):
    """PersistedSettings.json (parsed): drop the shop-size keys from
    Game.cfg [HUD]. Returns {key: old value} of what was removed."""
    removed = {}
    for f in (data or {}).get("files") or []:
        if str(f.get("name", "")).lower() != "game.cfg":
            continue
        for sec in f.get("sections") or []:
            if sec.get("name") != "HUD":
                continue
            keep = []
            for x in sec.get("settings") or []:
                if x.get("name") in SHOP_SIZE_KEYS:
                    removed[x["name"]] = x.get("value")
                else:
                    keep.append(x)
            sec["settings"] = keep
    return removed


SHOP_TAB_ITEM_SETS = "2"   # [ItemShop] CurrentTab: 0 Recommended, 1 All Items, 2 Item Sets


def _shop_tab_persisted(data, tab=SHOP_TAB_ITEM_SETS):
    """PersistedSettings.json (parsed): make Game.cfg [ItemShop] CurrentTab
    `tab` (the shop opens on the tab it was last left on). Returns the old
    value ("" if it wasn't set) when it changed, else None."""
    for f in (data or {}).get("files") or []:
        if str(f.get("name", "")).lower() != "game.cfg":
            continue
        secs = f.setdefault("sections", [])
        sec = next((x for x in secs if x.get("name") == "ItemShop"), None)
        if sec is None:
            sec = {"name": "ItemShop", "settings": []}
            secs.append(sec)
        sets = sec.setdefault("settings", [])
        cur = next((x for x in sets if x.get("name") == "CurrentTab"), None)
        if cur is None:
            sets.append({"name": "CurrentTab", "value": tab})
            return ""
        if str(cur.get("value")) != tab:
            old = str(cur.get("value"))
            cur["value"] = tab
            return old
        return None
    return None


def _shop_tab_gamecfg(text, tab=SHOP_TAB_ITEM_SETS):
    """game.cfg text: make [ItemShop] CurrentTab `tab`. Returns (new text,
    old value or None when unchanged; "" if it wasn't set)."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    section, head = "", None
    for i, line in enumerate(lines):
        st = line.strip()
        if st.startswith("[") and st.endswith("]"):
            section = st[1:-1]
            if section == "ItemShop":
                head = i
            continue
        if section == "ItemShop" and st.split("=", 1)[0].strip() == "CurrentTab" and "=" in st:
            old = st.split("=", 1)[1].strip()
            if old == tab:
                return text, None
            lines[i] = f"CurrentTab={tab}" + (nl if line.endswith(("\n", "\r")) else "")
            return "".join(lines), old
    if head is not None:
        lines.insert(head + 1, f"CurrentTab={tab}{nl}")
        return "".join(lines), ""
    if text and not text.endswith(("\n", "\r")):
        text += nl
    return text + f"[ItemShop]{nl}CurrentTab={tab}{nl}", ""


def _shop_fix_gamecfg(text):
    """game.cfg text: drop the shop-size keys from its [HUD] section.
    Returns (new text, {key: old value})."""
    out, removed, section = [], {}, ""
    for line in text.splitlines(keepends=True):
        st = line.strip()
        if st.startswith("[") and st.endswith("]"):
            section = st[1:-1]
        if section == "HUD" and "=" in st:
            k, v = st.split("=", 1)
            if k.strip() in SHOP_SIZE_KEYS:
                removed[k.strip()] = v.strip()
                continue
        out.append(line)
    return "".join(out), removed


# ── DDragon champion data ─────────────────────────────────────────────────────
class DDragon:
    def __init__(self):
        self._id_to_name: dict = {}
        self._name_to_id: dict = {}   # lowercase name → int id
        self._id_to_key:  dict = {}   # int id → internal key (e.g. "MissFortune")
        self._norm_to_id: dict = {}   # alnum-only name/key → int id (fuzzy match)
        self._version: str = None
        self._icon_dir = CONFIG_DIR / "champ_icons"
        self.source     = ""     # "network" | "cache" | "" (nothing loaded)
        self.last_error = ""     # why the last network attempt failed

    @staticmethod
    def _cache_file() -> Path:
        # Resolved at call time so tests (and a moved CONFIG_DIR) are honoured.
        return CONFIG_DIR / "ddragon_champions.json"

    def load(self) -> int:
        """Load champion data: Riot's DDragon CDN first, then the copy saved
        on disk by the last successful download. Returns how many champions
        are now known (0 = still nothing).

        Started with Windows, the tool can run before the network is up; the
        old single attempt then left every champion as a bare id for the
        whole session (op.gg asked for "champion 13"). Callers retry while
        this returns 0, and the disk copy means an offline start still has
        names. A failed attempt never wipes data that is already loaded."""
        try:
            ver  = requests.get(f"{DDRAGON_URL}/api/versions.json", timeout=8).json()[0]
            data = requests.get(
                f"{DDRAGON_URL}/cdn/{ver}/data/en_US/champion.json", timeout=10
            ).json()["data"]
            if not data:
                raise ValueError("empty champion list")
            self._apply(ver, data)
            self.source, self.last_error = "network", ""
            try:
                self._cache_file().parent.mkdir(parents=True, exist_ok=True)
                self._cache_file().write_text(
                    json.dumps({"version": ver, "data": data}), encoding="utf-8")
            except Exception as e:
                _dbg(f"[DDragon] cache write failed: {e}")
            return len(self._id_to_name)
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {str(e)[:120]}"
            _dbg(f"[DDragon] network load failed: {self.last_error}")
        if self._id_to_name:
            return len(self._id_to_name)       # keep what we already have
        try:
            cached = json.loads(self._cache_file().read_text(encoding="utf-8"))
            if cached.get("data"):
                self._apply(cached.get("version"), cached["data"])
                self.source = "cache"
                return len(self._id_to_name)
        except FileNotFoundError:
            pass
        except Exception as e:
            _dbg(f"[DDragon] cache read failed: {e}")
        return 0

    def _apply(self, ver, data: dict):
        """Build fresh lookup tables, then swap them in at once, so threads
        reading names mid-load never see a half-filled table."""
        id_to_name, name_to_id, id_to_key, norm_to_id = {}, {}, {}, {}
        id_to_tags = {}
        for champ in data.values():
            cid  = int(champ["key"])
            name = champ["name"]
            id_to_name[cid] = name
            name_to_id[name.lower()] = cid
            id_to_key[cid] = champ["id"]   # e.g. "MissFortune", "DrMundo"
            id_to_tags[cid] = list(champ.get("tags") or [])   # ["Marksman", ...]
            # Fuzzy index: strip spaces/punctuation so op.gg's varied name
            # formats ("Miss Fortune", "MissFortune", "Cho'Gath"/"Chogath",
            # "Dr. Mundo") all resolve to the right id.
            norm_to_id[self._norm(name)]        = cid
            norm_to_id[self._norm(champ["id"])] = cid
        self._name_to_id, self._id_to_key, self._norm_to_id = \
            name_to_id, id_to_key, norm_to_id
        self._id_to_tags = id_to_tags
        self._id_to_name = id_to_name     # last: all_ids() going truthy = ready
        if ver:
            self._version = ver

    @staticmethod
    def _norm(s: str) -> str:
        return _re.sub(r"[^a-z0-9]", "", str(s).lower())

    def find_id_fuzzy(self, name: str):
        """Resolve a champion id from a loosely-formatted name (e.g. op.gg's)."""
        cid = self.find_id(name)
        if cid is not None:
            return cid
        return self._norm_to_id.get(self._norm(name))

    def tags(self, champ_id) -> list:
        """DDragon's class tags for a champion, main one first (["Marksman"])."""
        try:
            return list(getattr(self, "_id_to_tags", {}).get(int(champ_id), []))
        except (TypeError, ValueError):
            return []

    def icon_file(self, champ_id: int, download: bool = True):
        """Local cached path to a champion's square icon PNG, downloading it
        once if needed. Returns None if unavailable (no data / no network).
        download=False only looks on disk (safe on any thread, never waits)."""
        key = self._id_to_key.get(int(champ_id))
        if not key or not self._version:
            return None
        try:
            path = self._icon_dir / f"{champ_id}.png"
            if path.exists() and path.stat().st_size > 0:
                return path
            if not download:
                return None
            self._icon_dir.mkdir(parents=True, exist_ok=True)
            url = f"{DDRAGON_URL}/cdn/{self._version}/img/champion/{key}.png"
            r = requests.get(url, timeout=8)
            if r.status_code == 200:
                path.write_bytes(r.content)
                return path
        except Exception:
            pass
        return None

    def spell_icon_file(self, spell_id: int, download: bool = True):
        """Local cached path to a summoner spell's icon PNG, downloading it once
        if needed. Returns None if unavailable (unknown spell / no network)."""
        img = SPELL_IMG.get(int(spell_id))
        if not img or not self._version:
            return None
        try:
            path = self._icon_dir / f"spell_{int(spell_id)}.png"
            if path.exists() and path.stat().st_size > 0:
                return path
            if not download:
                return None
            self._icon_dir.mkdir(parents=True, exist_ok=True)
            url = f"{DDRAGON_URL}/cdn/{self._version}/img/spell/{img}.png"
            r = requests.get(url, timeout=8)
            if r.status_code == 200:
                path.write_bytes(r.content)
                return path
        except Exception:
            pass
        return None

    def splash_file(self, champ_id: int, download: bool = True):
        """Local cached path to a champion's centred splash art (the backdrop
        of a scouting card), downloading it once. None if unavailable."""
        try:
            key = self._id_to_key.get(int(champ_id))
        except (TypeError, ValueError):
            return None
        if not key:
            return None
        try:
            path = self._icon_dir / f"splash_{int(champ_id)}.jpg"
            if path.exists() and path.stat().st_size > 0:
                return path
            if not download:
                return None
            self._icon_dir.mkdir(parents=True, exist_ok=True)
            for kind in ("centered", "splash"):
                r = requests.get(f"{DDRAGON_URL}/cdn/img/champion/{kind}/{key}_0.jpg",
                                 timeout=10)
                if r.status_code == 200 and r.content:
                    path.write_bytes(r.content)
                    return path
        except Exception:
            pass
        return None

    def item_icon_file(self, item_id: int):
        """Local cached path to an item's icon PNG (DDragon), downloading it
        once if needed. None if unavailable (no id / no data / no network)."""
        try:
            iid = int(item_id or 0)
        except (TypeError, ValueError):
            return None
        if not iid or not self._version:
            return None
        try:
            self._icon_dir.mkdir(parents=True, exist_ok=True)
            path = self._icon_dir / f"item_{iid}.png"
            if path.exists() and path.stat().st_size > 0:
                return path
            url = f"{DDRAGON_URL}/cdn/{self._version}/img/item/{iid}.png"
            r = requests.get(url, timeout=8)
            if r.status_code == 200:
                path.write_bytes(r.content)
                return path
        except Exception:
            pass
        return None

    def item_costs(self) -> dict:
        """{item id: full gold cost} from DDragon's item.json (the gold an
        item stands for, components included). Downloaded once per patch and
        kept on disk; {} when neither is available."""
        if getattr(self, "_item_costs", None):
            return self._item_costs
        path = CONFIG_DIR / "ddragon_items.json"
        costs, ver = {}, self._version
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if cached.get("costs") and (not ver or cached.get("version") == ver):
                costs = {int(k): int(v) for k, v in cached["costs"].items()}
        except Exception:
            pass
        if not costs and ver:
            try:
                data = requests.get(f"{DDRAGON_URL}/cdn/{ver}/data/en_US/item.json",
                                    timeout=10).json()["data"]
                costs = {int(k): int((v.get("gold") or {}).get("total") or 0)
                         for k, v in data.items() if str(k).isdigit()}
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"version": ver, "costs": costs}),
                                encoding="utf-8")
            except Exception as e:
                _dbg(f"[DDragon] item costs: {e}")
        if costs:
            self._item_costs = costs
        return costs

    def name(self, champ_id: int) -> str:
        return self._id_to_name.get(int(champ_id), str(champ_id))

    def opgg_name(self, champ_id: int):
        """Champion name in op.gg's UPPER_SNAKE_CASE (e.g. MISS_FORTUNE)."""
        key = self._id_to_key.get(int(champ_id))
        if not key:
            return None
        return _re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).upper()

    def find_id(self, name: str):
        return self._name_to_id.get(name.strip().lower())

    def all_display_names(self) -> list:
        return sorted(self._id_to_name.values())

    def all_ids(self) -> set:
        return set(self._id_to_name.keys())


# ── LCU API wrapper ───────────────────────────────────────────────────────────
class LCU:
    """Thin wrapper around the League Client's local HTTPS API."""

    def __init__(self):
        self._sess = None
        self._base = None
        self.install_dir = None

    def connect(self) -> bool:
        lf = self._find_lockfile()
        if lf is None:
            return False
        # lockfile format:  name:pid:port:password:protocol
        parts    = lf.read_text().strip().split(":")
        self.install_dir = lf.parent          # League's folder (Config\ lives here)
        port     = parts[2]
        password = parts[3]
        self._base = f"https://127.0.0.1:{port}"
        s = requests.Session()
        s.verify = False
        s.auth   = ("riot", password)
        self._sess = s
        return True

    def _find_lockfile(self):
        for proc in psutil.process_iter(["name", "exe"]):
            try:
                if proc.info["name"] and "LeagueClientUx" in proc.info["name"]:
                    lf = Path(proc.info["exe"]).parent / "lockfile"
                    if lf.exists():
                        return lf
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return None

    def ping(self) -> bool:
        try:
            return self.get("/lol-summoner/v1/current-summoner").status_code == 200
        except Exception:
            return False

    def get(self, ep: str, timeout: float = 5, params=None):
        return self._sess.get(f"{self._base}{ep}", timeout=timeout, params=params)

    def post(self, ep: str, body=None):
        return self._sess.post(f"{self._base}{ep}", json=body, timeout=5)

    def patch(self, ep: str, body=None):
        return self._sess.patch(f"{self._base}{ep}", json=body, timeout=5)

    def put(self, ep: str, body=None):
        return self._sess.put(f"{self._base}{ep}", json=body, timeout=5)

    def delete(self, ep: str):
        return self._sess.delete(f"{self._base}{ep}", timeout=5)

    def complete_action(self, action_id: int):
        return self._sess.post(
            f"{self._base}/lol-champ-select/v1/session/actions/{action_id}/complete",
            json={}, timeout=5
        )


# ── Scouting: the League client's own match history ─────────────────────────
# The LCU serves any player's recent games (by puuid), the full game with all
# ten players' end-of-game stats, and a per-minute timeline with every kill
# (verified live 2026-12-05). That is the only source with *when* someone died,
# so early-game habits — first blood given, deaths before 10, solo deaths,
# lane gold/CS diffs, thrown leads — come from here, not op.gg.
#   GET /lol-summoner/v1/alias/lookup?gameName=&tagLine=     → puuid
#   GET /lol-match-history/v1/products/lol/{puuid}/matches   → own stats only
#   GET /lol-match-history/v1/games/{gameId}                 → all ten players
#   GET /lol-match-history/v1/game-timelines/{gameId}        → frames + kills
# Riot's lane/role labels in that data are unreliable (two junglers, no top
# was the first sample), so roles are worked out from smite/jungle CS and
# where each player stands in minutes 2-14.
SCOUT_MH_GAMES   = 10      # recent Summoner's Rift games digested per player
SCOUT_MH_SCAN    = 40      # how far back the match list is read to find them
SCOUT_HIST_SCAN  = 100     # match-list games read for the champion record (the client's cap)
SCOUT_MH_BOT_QUEUES = {830, 840, 850, 870, 880, 890}
SMITE_SPELL_ID   = 11


def _mh_lane_of(x, y):
    """Lane label for a map position on Summoner's Rift (0..~14800 square,
    blue base bottom-left), or None for jungle/river/base."""
    try:
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        return None
    if abs(x - y) < 1800 and 2500 < x < 12300:
        return "MIDDLE"
    if (x < 3300 and y > 4500) or (y > 11500 and x < 10300):
        return "TOP"
    if (y < 3300 and x > 4500) or (x > 11500 and y < 10300):
        return "BOTTOM"
    return None


def _mh_frame(timeline, minute):
    frames = (timeline or {}).get("frames") or []
    if minute < len(frames):
        return frames[minute].get("participantFrames") or {}
    return None


def _mh_pf(frame, pid):
    if not frame:
        return {}
    return frame.get(str(pid)) or frame.get(pid) or {}


def _mh_role_map(game, timeline) -> dict:
    """{participantId: TOP/JUNGLE/MIDDLE/BOTTOM/UTILITY}. A team whose roles
    can't be told apart is left out, so lane comparisons simply skip it."""
    from itertools import permutations
    frames = (timeline or {}).get("frames") or []
    teams: dict = {}
    for p in (game or {}).get("participants") or []:
        teams.setdefault(p.get("teamId"), []).append(p)
    out = {}
    for _team, members in teams.items():
        if len(members) != 5:
            continue
        f8 = _mh_frame(timeline, min(8, max(0, len(frames) - 1)))

        def jcs(p):
            smite = SMITE_SPELL_ID in (p.get("spell1Id"), p.get("spell2Id"))
            return (int(_mh_pf(f8, p["participantId"]).get("jungleMinionsKilled") or 0),
                    smite)
        jungler = max(members, key=jcs)
        if jcs(jungler)[0] < 8 and not jcs(jungler)[1]:
            continue                       # nobody jungled — can't place roles
        rest = [p for p in members if p is not jungler]
        counts = {}
        for p in rest:
            c = {"TOP": 0, "MIDDLE": 0, "BOTTOM": 0}
            for m in range(2, min(15, len(frames))):
                pos = _mh_pf(_mh_frame(timeline, m), p["participantId"]).get("position") or {}
                lane = _mh_lane_of(pos.get("x"), pos.get("y"))
                if lane:
                    c[lane] += 1
            counts[p["participantId"]] = c
        best, best_score = None, -1
        for perm in set(permutations(["TOP", "MIDDLE", "BOTTOM", "BOTTOM"])):
            score = sum(counts[p["participantId"]][r] for p, r in zip(rest, perm))
            if score > best_score:
                best, best_score = perm, score
        if not best or best_score <= 0:
            continue
        out[jungler["participantId"]] = "JUNGLE"
        bot = []
        for p, r in zip(rest, best):
            out[p["participantId"]] = r
            if r == "BOTTOM":
                bot.append(p)
        f10 = _mh_frame(timeline, min(10, max(0, len(frames) - 1)))
        sup = min(bot, key=lambda p: (
            int(_mh_pf(f10, p["participantId"]).get("minionsKilled") or 0),
            int(p.get("stats", {}).get("totalMinionsKilled") or 0)))
        out[sup["participantId"]] = "UTILITY"
    return out


def _mh_scoutable(g) -> bool:
    """A match-list entry worth digesting: a real PvP Summoner's Rift game."""
    try:
        return (int(g.get("mapId") or 0) == 11
                and int(g.get("queueId") or 0) > 0
                and int(g.get("queueId") or 0) not in SCOUT_MH_BOT_QUEUES
                and int(g.get("gameDuration") or 0) >= 600)
    except (TypeError, ValueError):
        return False


def _mh_light(g):
    """One match-list entry as a small record of the player's own numbers
    (champion, result, K/D/A, CS) — for the champion record, which reads many
    more games than are digested. None for anything but a real PvP
    Summoner's Rift game."""
    try:
        if int(g.get("mapId") or 0) != 11:
            return None
        q = int(g.get("queueId") or 0)
        dur = int(g.get("gameDuration") or 0)
        if q <= 0 or q in SCOUT_MH_BOT_QUEUES or dur < 300:
            return None
        p = (g.get("participants") or [{}])[0] or {}
        st = p.get("stats") or {}
        return {"gid": str(g.get("gameId", "")), "cid": int(p.get("championId") or 0),
                "win": bool(st.get("win")), "k": int(st.get("kills") or 0),
                "d": int(st.get("deaths") or 0), "a": int(st.get("assists") or 0),
                "cs": int(st.get("totalMinionsKilled") or 0)
                      + int(st.get("neutralMinionsKilled") or 0),
                "dur": dur, "when": int(g.get("gameCreation") or 0)}
    except (TypeError, ValueError, AttributeError, IndexError):
        return None


def _scout_mastery_map(rows):
    """/lol-champion-mastery/v1/{puuid}/champion-mastery → {champion id:
    {level, points, last (epoch ms)}}."""
    out = {}
    for r in rows or []:
        try:
            out[int(r["championId"])] = {"level": int(r.get("championLevel") or 0),
                                         "points": int(r.get("championPoints") or 0),
                                         "last": int(r.get("lastPlayTime") or 0)}
        except (TypeError, ValueError, KeyError):
            continue
    return out


def _mh_digest(game, timeline, puuid):
    """Everything scouting wants from one game, for the player with `puuid`.
    Pure: takes the LCU's /games/{id} and /game-timelines/{id} payloads."""
    game = game or {}
    pid = None
    for ident in game.get("participantIdentities") or []:
        if (ident.get("player") or {}).get("puuid") == puuid:
            pid = ident.get("participantId")
            break
    parts = {p.get("participantId"): p for p in game.get("participants") or []}
    me = parts.get(pid)
    if me is None:
        return None
    st = me.get("stats") or {}
    team = me.get("teamId")
    mates = [p for p in parts.values() if p.get("teamId") == team]
    foes = {p.get("participantId") for p in parts.values() if p.get("teamId") != team}
    tsum = lambda key: sum(int((p.get("stats") or {}).get(key) or 0) for p in mates)
    dur = int(game.get("gameDuration") or 0)
    roles = _mh_role_map(game, timeline)
    role = roles.get(pid)
    opp = next((q for q, r in roles.items() if r == role and q in foes), None) \
        if role else None

    d = {
        "gid": str(game.get("gameId", "")), "when": int(game.get("gameCreation") or 0),
        "queue": int(game.get("queueId") or 0), "dur": dur,
        "win": bool(st.get("win")), "champ_id": int(me.get("championId") or 0),
        "role": role,
        "k": int(st.get("kills") or 0), "d": int(st.get("deaths") or 0),
        "a": int(st.get("assists") or 0),
        "team_kills": tsum("kills"),
        "dmg": int(st.get("totalDamageDealtToChampions") or 0),
        "team_dmg": tsum("totalDamageDealtToChampions"),
        "taken": int(st.get("totalDamageTaken") or 0),
        "team_taken": tsum("totalDamageTaken"),
        "heal": int(st.get("totalHeal") or 0),
        "cc": int(st.get("timeCCingOthers") or 0),
        "vision": int(st.get("visionScore") or 0),
        "wards_placed": int(st.get("wardsPlaced") or 0),
        "wards_killed": int(st.get("wardsKilled") or 0),
        "turret_dmg": int(st.get("damageDealtToTurrets") or 0),
        "spree": int(st.get("largestKillingSpree") or 0),
        "multi": int(st.get("largestMultiKill") or 0),
        "fb_kill": bool(st.get("firstBloodKill")) or bool(st.get("firstBloodAssist")),
        "surrender": bool(st.get("gameEndedInSurrender")),
        "fb_victim": False, "deaths10": 0, "deaths15": 0, "solo_deaths15": 0,
        "solo_kills15": 0, "ganked15": 0, "executed": 0, "first_death": None,
        "csd10": None, "gd15": None, "team_gd15": None,
        "inv14": 0,          # kills they were in on (kill or assist) before 14
        "roam14": 0,         # …of those, on a lane other than their own
        "first_gank": None,  # jungle: lane of their first kill involvement < 10
    }
    group = lambda r: {"BOTTOM": "BOT", "UTILITY": "BOT"}.get(r, r)
    kills = []
    for fr in (timeline or {}).get("frames") or []:
        for ev in fr.get("events") or []:
            if ev.get("type") == "CHAMPION_KILL":
                kills.append(ev)
    kills.sort(key=lambda e: int(e.get("timestamp") or 0))
    if kills and kills[0].get("victimId") == pid:
        d["fb_victim"] = True
    bot_lane = role in ("BOTTOM", "UTILITY")
    for ev in kills:
        ts = int(ev.get("timestamp") or 0)
        killer = ev.get("killerId")
        helpers = [a for a in ev.get("assistingParticipantIds") or [] if a in foes]
        if ev.get("victimId") == pid:
            if d["first_death"] is None:
                d["first_death"] = ts // 1000
            if killer not in foes:
                d["executed"] += 1                  # tower / minions / monster
            if ts < 600_000:
                d["deaths10"] += 1
            if ts < 900_000:
                d["deaths15"] += 1
                if killer in foes and not helpers:
                    d["solo_deaths15"] += 1
                if killer in foes and 1 + len(helpers) >= (3 if bot_lane else 2):
                    d["ganked15"] += 1
        else:
            if killer == pid and ts < 900_000 and not ev.get("assistingParticipantIds"):
                d["solo_kills15"] += 1
            involved = killer == pid or pid in (ev.get("assistingParticipantIds") or [])
            if involved and ts < 840_000:
                d["inv14"] += 1
                where = group(roles.get(ev.get("victimId")))
                if role and where and where != "JUNGLE":
                    if role != "JUNGLE" and where != group(role):
                        d["roam14"] += 1
                    if role == "JUNGLE" and ts < 600_000 and d["first_gank"] is None:
                        d["first_gank"] = where

    f10, f15 = _mh_frame(timeline, 10), _mh_frame(timeline, 15)
    if opp is not None and f10:
        mine, theirs = _mh_pf(f10, pid), _mh_pf(f10, opp)
        if mine and theirs:
            cs = lambda f: int(f.get("minionsKilled") or 0) + int(f.get("jungleMinionsKilled") or 0)
            d["csd10"] = cs(mine) - cs(theirs)
    if f15:
        if opp is not None:
            mine, theirs = _mh_pf(f15, pid), _mh_pf(f15, opp)
            if mine and theirs:
                d["gd15"] = int(mine.get("totalGold") or 0) - int(theirs.get("totalGold") or 0)
        ours = sum(int(_mh_pf(f15, p.get("participantId")).get("totalGold") or 0) for p in mates)
        theirs = sum(int(_mh_pf(f15, q).get("totalGold") or 0) for q in foes)
        if ours and theirs:
            d["team_gd15"] = ours - theirs
    return d


# What a normal game looks like per role — means over 600 player-games read
# from the live client 2026-12-05 (60 recent SR games, all ten players each).
# A tag fires only when a player is far from the norm FOR THE ROLES THEY
# PLAYED: dying once before 10 min is normal (70% of games), bot laners hit
# towers hard, supports CC a lot. Columns: first-blood victim rate, deaths
# before 10, solo deaths <15, solo kills <15, deaths to ganks <15, deaths,
# kill participation, team-damage share, damage-taken share, vision/min,
# wards cleared, tower damage, CC seconds, kills involved <14, roam kills <14.
_SCOUT_BASE_KEYS = ("fbv", "d10", "sd15", "sk15", "gk15", "deaths", "kp", "dmg",
                    "taken", "vpm", "wk", "tur", "cc", "inv14", "roam14")
_SCOUT_BASE = {r: dict(zip(_SCOUT_BASE_KEYS, v)) for r, v in {
    "TOP":     (.12, 1.31, 1.33, 1.43, .84, 6.1, .36, .23, .24, .72, 1.1, 8600, 30, 2.6, .30),
    "JUNGLE":  (.05, 0.93, 0.51, 0.58, 1.44, 6.2, .49, .17, .23, .82, 2.7, 2200, 30, 4.5, 0.0),
    "MIDDLE":  (.09, 1.06, 1.05, 1.12, .96, 6.0, .43, .23, .18, .65, 1.4, 6700, 26, 3.2, .91),
    "BOTTOM":  (.11, 1.41, 0.41, 0.19, .60, 6.7, .51, .23, .17, .67, 1.9, 7500, 20, 4.65, .24),
    "UTILITY": (.12, 1.44, 0.22, 0.19, .88, 7.1, .55, .13, .18, 1.94, 4.8, 2000, 47, 4.9, .35),
    None:      (.10, 1.23, 0.70, 0.70, .94, 6.4, .47, .20, .20, .96, 2.4, 5400, 30, 4.0, .36),
}.items()}
_LANE_WORD = {"TOP": "top", "MIDDLE": "mid", "BOT": "bot"}


def _scout_expect(ds, key):
    """What `key` would average over these games for a normal player in the
    same roles (_SCOUT_BASE)."""
    return sum(_SCOUT_BASE.get(d.get("role"), _SCOUT_BASE[None])[key]
               for d in ds) / max(1, len(ds))


def _scout_main_role(ds):
    n = len(ds)
    best = max(("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"),
               key=lambda r: sum(1 for d in ds if d.get("role") == r))
    return best if sum(1 for d in ds if d.get("role") == best) >= n / 2 else None


def _scout_k(v):
    """1234 → '+1.2k', -380 → '-380' (signed, short)."""
    return f"{v / 1000:+.1f}k" if abs(v) >= 1000 else f"{round(v):+d}"


def _scout_form_stats(digests, compact=False):
    """The stat tiles on a scouting card: [(label, value, mood)], mood
    'good' / 'bad' / None — judged against what's normal for the roles the
    player played, the same yardstick the tags use. [] with no games."""
    ds = [d for d in (digests or []) if d]
    n = len(ds)
    if not n:
        return []
    exp = lambda key: _scout_expect(ds, key)
    avg = lambda f, pool=None: sum(f(d) for d in (pool or ds)) / max(1, len(pool or ds))
    support = _scout_main_role(ds) == "UTILITY"
    mood = lambda hi, lo: "good" if hi else ("bad" if lo else None)
    out = []
    w = sum(1 for d in ds if d["win"])
    out.append((f"LAST {n}", f"{w}W {n - w}L", mood(w / n >= 0.7, w / n <= 0.3)))
    k, dd, a = (sum(d[x] for d in ds) for x in ("k", "d", "a"))
    kda = (k + a) / max(1, dd)
    out.append(("KDA", f"{kda:.1f}", mood(kda >= 3.5, kda <= 1.5)))
    d10 = avg(lambda d: d["deaths10"])
    out.append(("DEATHS <10M", f"{d10:.1f}",
                mood(d10 <= max(0.0, exp("d10") - 0.5), d10 >= exp("d10") + 0.5)))
    if not compact:
        fbv = sum(1 for d in ds if d["fb_victim"])
        out.append(("FB GIVEN", f"{fbv}/{n}",
                    mood(False, fbv >= 3 and fbv / n >= max(0.25, 2.5 * exp("fbv")))))
        lane = [d for d in ds if d.get("csd10") is not None]
        if len(lane) >= 3 and not support:
            c = avg(lambda d: d["csd10"], lane)
            out.append(("CS @10", f"{round(c):+d}", mood(c >= 10, c <= -10)))
    lane = [d for d in ds if d.get("gd15") is not None]
    if len(lane) >= 3:
        g, cut = avg(lambda d: d["gd15"], lane), (400 if support else 700)
        out.append(("GOLD @15", _scout_k(g), mood(g >= cut, g <= -cut)))
    kp = avg(lambda d: (d["k"] + d["a"]) / max(1, d["team_kills"]))
    out.append(("KILL PART.", f"{kp:.0%}", mood(kp >= exp("kp") + 0.10, kp <= exp("kp") - 0.10)))
    if not compact:
        dm = avg(lambda d: d["dmg"] / max(1, d["team_dmg"]))
        out.append(("DMG SHARE", f"{dm:.0%}",
                    mood(dm >= exp("dmg") + 0.06, not support and dm <= exp("dmg") - 0.06)))
        v = avg(lambda d: d["vision"] / max(1.0, d["dur"] / 60))
        out.append(("VISION/MIN", f"{v:.1f}", mood(v >= exp("vpm") * 1.35, v <= exp("vpm") * 0.65)))
    return out


class _ScoutTag(str):
    """A Scouting tag's text that also carries why the player got it (shown
    when the tag is hovered)."""
    why = ""


def _why(text, why):
    t = _ScoutTag(text)
    t.why = why
    return t


def _scout_deep_tags(digests, champ_id=0, basis="", champ_digests=None):
    """Tags from the client's match history digests: [(text, color)], early
    game first. Each one compares the player with what's normal for the
    roles they played (_SCOUT_BASE), so only real outliers show; rates need
    ≥ 4 games. Text is 'Trait (number)' — compact cards drop the bracket.
    `basis` names which games these are ('as support', 'on Lux') for the
    reasons; `champ_digests` (default: the same games) feed the record on
    this champion."""
    ds = [d for d in (digests or []) if d]
    n = len(ds)
    if n < 4:
        return []
    on = f" {basis}" if basis else ""
    tags = []
    cnt = lambda f: sum(1 for d in ds if f(d))
    mean = lambda f, pool=None: (sum(f(d) for d in (pool or ds)) / max(1, len(pool or ds)))
    exp = lambda key: _scout_expect(ds, key)
    main_role = _scout_main_role(ds)
    support = main_role == "UTILITY"
    jungle = main_role == "JUNGLE"

    # ── early game ──
    fbv = cnt(lambda d: d["fb_victim"])
    if fbv >= 3 and fbv / n >= max(0.25, 2.5 * exp("fbv")):
        tags.append((_why(f"🎁 Gives first blood ({fbv} of {n})", f"In their last {n} games{on}: they gave up first blood {fbv} times. Normal for their role is about {exp('fbv') * n:.1f}. Shown at 3+ games and 2.5x the usual rate."), RED))
    fbk = cnt(lambda d: d["fb_kill"])
    if fbk >= 3 and fbk / n >= 0.3:
        tags.append((_why(f"🗡 Hunts first blood ({fbk} of {n})", f"In their last {n} games{on}: they got first blood {fbk} times. Shown at 3+ games and 30% of games."), GOLD))
    d10 = mean(lambda d: d["deaths10"])
    if d10 >= exp("d10") + 0.5:
        tags.append((_why(f"🪦 Dies early ({d10:.1f} deaths <10m, usual {exp('d10'):.1f})", f"In their last {n} games{on}: {d10:.1f} deaths before 10 minutes per game; {exp('d10'):.1f} is normal for their role. Shown at 0.5 above normal."), RED))
    elif n >= 6 and d10 <= 0.4:
        tags.append((_why(f"🧘 Safe early game ({d10:.1f} deaths <10m)", f"In their last {n} games{on}: only {d10:.1f} deaths before 10 minutes per game. Shown at 0.4 or fewer over 6+ games."), TEAL))
    sd = mean(lambda d: d["solo_deaths15"])
    if sd >= max(1.0, exp("sd15") + 0.6):
        tags.append((_why(f"🥩 Gets solo-killed ({sd:.1f}/game <15m)", f"In their last {n} games{on}: killed by a single enemy, with no help, {sd:.1f} times per game before 15 minutes; {exp('sd15'):.1f} is normal for their role."), RED))
    sk = mean(lambda d: d["solo_kills15"])
    if sk >= max(1.0, exp("sk15") + 0.6):
        tags.append((_why(f"🥊 Lane bully ({sk:.1f} solo kills/game <15m)", f"In their last {n} games{on}: killed an enemy alone, with no assists, {sk:.1f} times per game before 15 minutes; {exp('sk15'):.1f} is normal for their role."), GOLD))
    gk = mean(lambda d: d["ganked15"])
    if not jungle and gk >= exp("gk15") + 0.5:
        tags.append((_why(f"🧲 Gank magnet ({gk:.1f} gank deaths/game <15m)", f"In their last {n} games{on}: killed by two or more enemies (three or more in bot lane) {gk:.1f} times per game before 15 minutes; {exp('gk15'):.1f} is normal for their role."), RED))
    lane = [d for d in ds if d.get("csd10") is not None]
    if len(lane) >= 3 and not support:
        c = mean(lambda d: d["csd10"], lane)
        if c >= 10:
            tags.append((_why(f"📈 Wins lane ({round(c):+d} CS @10)", f"Over {len(lane)} games{on}: {c:+.0f} CS against their lane opponent at 10 minutes on average. Shown at +10 or more."), GREEN))
        elif c <= -10:
            tags.append((_why(f"🐢 Loses lane ({round(c):+d} CS @10)", f"Over {len(lane)} games{on}: {c:+.0f} CS against their lane opponent at 10 minutes on average. Shown at -10 or less."), RED))
    lane = [d for d in ds if d.get("gd15") is not None]
    if len(lane) >= 3:
        g, cut = mean(lambda d: d["gd15"], lane), (400 if support else 700)
        if g >= cut:
            tags.append((_why(f"💰 Ahead at 15 ({_scout_k(g)} gold vs lane)", f"Over {len(lane)} games{on}: {g:+,.0f} gold against their lane opponent at 15 minutes on average. Shown at +{cut:,}."), GREEN))
        elif g <= -cut:
            tags.append((_why(f"💸 Behind at 15 ({_scout_k(g)} gold vs lane)", f"Over {len(lane)} games{on}: {g:+,.0f} gold against their lane opponent at 15 minutes on average. Shown at -{cut:,}."), RED))
    inv = mean(lambda d: d["inv14"])
    if inv >= exp("inv14") + 1.5:
        tags.append((_why(f"⚡ Early skirmisher ({inv:.1f} kills in <14m)", f"In their last {n} games{on}: in on {inv:.1f} kills (kill or assist) before 14 minutes per game; {exp('inv14'):.1f} is normal for their role."), GOLD))
    elif inv <= min(1.5, exp("inv14") - 1.5):
        tags.append((_why(f"🐑 Passive early ({inv:.1f} kills in <14m)", f"In their last {n} games{on}: in on only {inv:.1f} kills (kill or assist) before 14 minutes per game; {exp('inv14'):.1f} is normal for their role."), MUTED))
    roam = mean(lambda d: d["roam14"])
    if not jungle and roam >= exp("roam14") + 0.6:
        tags.append((_why(f"🛼 Roams ({roam:.1f} kills in other lanes <14m)", f"In their last {n} games{on}: in on {roam:.1f} kills per game in other lanes before 14 minutes; {exp('roam14'):.1f} is normal for their role."), GOLD))
    if jungle:
        firsts = [d["first_gank"] for d in ds
                  if d.get("role") == "JUNGLE" and d.get("first_gank")]
        if len(firsts) >= 4:
            top = max(set(firsts), key=firsts.count)
            if firsts.count(top) / len(firsts) >= 0.6:
                tags.append((_why(f"🗺 Ganks {_LANE_WORD.get(top, top)} first"
                                  f" ({firsts.count(top)} of {len(firsts)})",
                                  f"In {len(firsts)} jungle games, their first gank before 10 "
                                  f"minutes went {_LANE_WORD.get(top, top)} {firsts.count(top)} "
                                  f"times."), GOLD))

    # ── how their games go ──
    wins = [d for d in ds if d["win"]]
    losses = [d for d in ds if not d["win"]]
    throws = cnt(lambda d: not d["win"] and (d.get("team_gd15") or 0) >= 2500)
    if throws >= 2 and throws / max(1, len(losses)) >= 0.3:
        tags.append((_why(f"🤡 Throws leads (lost {throws} up 2.5k+ at 15)", f"In their last {n} games{on}: lost {throws} of their {len(losses)} losses while their team was 2,500+ gold ahead at 15 minutes."), RED))
    comebacks = cnt(lambda d: d["win"] and (d.get("team_gd15") or 0) <= -2500)
    if comebacks >= 2 and comebacks / max(1, len(wins)) >= 0.3:
        tags.append((_why(f"🧗 Comes back (won {comebacks} down 2.5k+ at 15)", f"In their last {n} games{on}: won {comebacks} of their {len(wins)} wins from 2,500+ gold behind at 15 minutes."), GREEN))
    early_ff = cnt(lambda d: not d["win"] and d["dur"] < 1260)
    if early_ff >= 3 and early_ff / max(1, len(losses)) >= 0.4:
        tags.append((_why(f"🏳 Surrenders fast ({early_ff} of {len(losses)} losses <21m)", f"In their last {n} games{on}: {early_ff} of their {len(losses)} losses ended before 21 minutes (an early surrender)."), MUTED))
    deaths = mean(lambda d: d["d"])
    if deaths >= exp("deaths") + 2:
        tags.append((_why(f"⚰️ Grey-screen enjoyer ({deaths:.1f} deaths/game)", f"In their last {n} games{on}: {deaths:.1f} deaths per game; {exp('deaths'):.1f} is normal for their role. Shown at 2 above normal."), RED))
    elif deaths <= exp("deaths") - 2:
        tags.append((_why(f"🛡 Hard to kill ({deaths:.1f} deaths/game)", f"In their last {n} games{on}: {deaths:.1f} deaths per game; {exp('deaths'):.1f} is normal for their role. Shown at 2 below normal."), TEAL))
    execs = sum(d["executed"] for d in ds)
    if execs >= 3:
        tags.append((_why(f"🏰 Dives towers ({execs} tower/minion deaths)", f"In their last {n} games{on}: died to towers or minions {execs} times in all."), RED))
    kp = mean(lambda d: (d["k"] + d["a"]) / max(1, d["team_kills"]))
    if kp >= exp("kp") + 0.10:
        tags.append((_why(f"🧩 Always in fights ({kp:.0%} KP)", f"In their last {n} games{on}: in on {kp:.0%} of their team's kills; {exp('kp'):.0%} is normal for their role."), TEAL))
    elif kp <= exp("kp") - 0.10:
        tags.append((_why(f"🍿 Spectator ({kp:.0%} KP)", f"In their last {n} games{on}: in on only {kp:.0%} of their team's kills; {exp('kp'):.0%} is normal for their role."), RED))
    share = mean(lambda d: d["dmg"] / max(1, d["team_dmg"]))
    if share >= exp("dmg") + 0.06:
        tags.append((_why(f"💥 Main carry ({share:.0%} of team dmg)", f"In their last {n} games{on}: dealt {share:.0%} of their team's damage to champions; {exp('dmg'):.0%} is normal for their role."), GOLD))
    elif not support and share <= exp("dmg") - 0.06:
        tags.append((_why(f"🕊 Pacifist ({share:.0%} of team dmg)", f"In their last {n} games{on}: dealt only {share:.0%} of their team's damage to champions; {exp('dmg'):.0%} is normal for their role."), RED))
    tank = mean(lambda d: d["taken"] / max(1, d["team_taken"]))
    if tank >= exp("taken") + 0.05:
        tags.append((_why(f"🧱 Frontline ({tank:.0%} of dmg taken)", f"In their last {n} games{on}: took {tank:.0%} of the damage their team took; {exp('taken'):.0%} is normal for their role."), TEAL))
    vpm = mean(lambda d: d["vision"] / max(1.0, d["dur"] / 60))
    if vpm >= exp("vpm") * 1.35:
        tags.append((_why(f"🔭 Vision control ({vpm:.1f}/min, usual {exp('vpm'):.1f})", f"In their last {n} games{on}: vision score {vpm:.1f} per minute; {exp('vpm'):.1f} is normal for their role."), GREEN))
    elif vpm <= exp("vpm") * 0.65:
        tags.append((_why(f"🦇 Plays blind ({vpm:.1f} vision/min)", f"In their last {n} games{on}: vision score {vpm:.1f} per minute; {exp('vpm'):.1f} is normal for their role."), RED))
    wk = mean(lambda d: d["wards_killed"])
    if n >= 6 and wk < 0.4 and exp("wk") >= 1:
        tags.append((_why("🚧 Never clears wards", f"In their last {n} games{on}: cleared {wk:.1f} enemy wards per game, where about {exp('wk'):.0f} is normal for their role."), RED))
    elif wk >= exp("wk") + 3:
        tags.append((_why(f"🧹 Ward janitor ({wk:.0f} cleared/game)", f"In their last {n} games{on}: cleared {wk:.1f} enemy wards per game; {exp('wk'):.1f} is normal for their role."), GREEN))
    tur = mean(lambda d: d["turret_dmg"])
    if tur >= exp("tur") + 3500:
        tags.append((_why(f"🏗 Split pusher ({tur / 1000:.1f}k tower dmg/game)", f"In their last {n} games{on}: {tur:,.0f} damage to towers per game; {exp('tur'):,.0f} is normal for their role."), GOLD))
    cc = mean(lambda d: d["cc"])
    if cc >= exp("cc") + 15:
        tags.append((_why(f"⛓ CC machine ({cc:.0f}s/game)", f"In their last {n} games{on}: {cc:.0f} seconds of crowd control on enemies per game; {exp('cc'):.0f} is normal for their role."), TEAL))
    spree = max(d["spree"] for d in ds)
    if spree >= 12:
        tags.append((_why(f"👑 Snowballs ({spree}-kill spree)", f"In their last {n} games{on}: their longest killing spree was {spree} kills. Shown at 12+."), GOLD))
    if champ_id:
        every = [d for d in (champ_digests if champ_digests is not None else ds) if d]
        mine = [d for d in every if d.get("champ_id") == champ_id]
        if len(mine) >= 3:
            w = sum(1 for d in mine if d["win"])
            tags.append((_why(f"📊 {w}W {len(mine) - w}L on this champ (last {len(every)})",
                              f"In their last {len(every)} games: {w} wins and "
                              f"{len(mine) - w} losses on the champion they have now."),
                         GREEN if w / len(mine) >= 0.6 else
                         (RED if w / len(mine) <= 0.4 else MUTED)))
    return tags


# Which group a tag goes in on the card, by its unique glyph: weak spots
# (what to exploit / cover), strengths (what to respect) and notes. A glyph
# not listed here is grouped by its colour.
_SCOUT_TAG_KIND = {
    # client history
    "🎁": "weak", "🪦": "weak", "🥩": "weak", "🧲": "weak", "🐢": "weak",
    "💸": "weak", "🤡": "weak", "🏳": "weak", "⚰️": "weak", "🏰": "weak",
    "🍿": "weak", "🕊": "weak", "🦇": "weak", "🚧": "weak",
    "🔀": "weak",
    "🗡": "strong", "🧘": "strong", "🥊": "strong", "📈": "strong",
    "💰": "strong", "⚡": "strong", "🛼": "strong", "🧗": "strong",
    "🛡": "strong", "🧩": "strong", "💥": "strong", "🔭": "strong",
    "🧹": "strong", "🏗": "strong", "⛓": "strong", "👑": "strong",
    "🐑": "info", "🗺": "info", "🧱": "info", "🤝": "info", "⏳": "info",
    # op.gg
    "🔥": "strong", "😈": "strong", "☠️": "strong", "🚀": "strong",
    "🌾": "strong", "🧮": "strong", "👁": "strong", "💀": "strong", "🔪": "strong",
    "📉": "weak", "🧊": "weak", "🐟": "weak", "⚔️": "weak", "🕸": "weak", "🙈": "weak",
    "💤": "info", "🎖": "info", "🩸": "info", "🌱": "info", "🏅": "info",
    "🎯": "info", "🔂": "info", "🃏": "info", "🎮": "info", "🧭": "info",
    "🎭": "info", "🎲": "info", "🎢": "info", "🌙": "info", "👻": "info",
}


# Tags that only restate a stat tile: hidden on cards that show the tile.
_SCOUT_TILE_TAGS = {"GOLD @15": ("💰", "💸"), "CS @10": ("📈", "🐢"),
                    "KILL PART.": ("🧩",), "DMG SHARE": ("💥",), "VISION/MIN": ("🔭",),
                    "KDA": ("📉",)}   # 📉 = op.gg's low ranked WR, already in the header


def _scout_tag_kind(text, color=None):
    glyph = str(text).split(" ", 1)[0]
    kind = _SCOUT_TAG_KIND.get(glyph) or _SCOUT_TAG_KIND.get(glyph.rstrip("️"))
    if kind:
        return kind
    if color == RED:
        return "weak"
    if color in (GREEN, GOLD):
        return "strong"
    return "info"


def _scout_group_tags(tags):
    """{'weak': [...], 'strong': [...], 'info': [...]}, order kept."""
    out = {"weak": [], "strong": [], "info": []}
    for text, color in tags or []:
        out[_scout_tag_kind(text, color)].append((text, color))
    return out


# ── Lanes on the Scouting page ──────────────────────────────────────────────
# Riot only names positions in ranked/draft; everywhere else the lane is
# worked out from what each player brought and what they usually play, then
# the five lanes are shared out so the team's total fit is best.
SCOUT_LANES = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
_SCOUT_LANE_ALIAS = {"top": "TOP", "jungle": "JUNGLE", "jg": "JUNGLE",
                     "middle": "MIDDLE", "mid": "MIDDLE", "bottom": "BOTTOM",
                     "bot": "BOTTOM", "adc": "BOTTOM", "carry": "BOTTOM",
                     "utility": "UTILITY", "support": "UTILITY", "sup": "UTILITY"}
# summoner spell → lane evidence (11 Smite, 7 Heal, 3 Exhaust, 12 Teleport,
# 21 Barrier, 14 Ignite, 1 Cleanse)
_SCOUT_SPELL_LANE = {11: {"JUNGLE": 8.0}, 7: {"BOTTOM": 2.5}, 3: {"UTILITY": 2.0},
                     12: {"TOP": 1.5, "MIDDLE": 0.5}, 21: {"MIDDLE": 1.0},
                     14: {"UTILITY": 0.6, "MIDDLE": 0.6}, 1: {"BOTTOM": 1.0}}
# DDragon's main class tag → lane evidence (weak: history beats it)
_SCOUT_CLASS_LANE = {"Marksman": {"BOTTOM": 2.5}, "Support": {"UTILITY": 2.5},
                     "Mage": {"MIDDLE": 1.0, "UTILITY": 0.4}, "Assassin": {"MIDDLE": 1.2},
                     "Fighter": {"TOP": 1.2, "JUNGLE": 0.4},
                     "Tank": {"TOP": 1.0, "UTILITY": 0.5}}


def _scout_lane_norm(pos):
    """'middle' / 'MID' / 'ADC' / 'SUPPORT' … → one of SCOUT_LANES, or None."""
    return _SCOUT_LANE_ALIAS.get(str(pos or "").strip().lower())


def _scout_lane_scores(hint):
    """How well each lane fits one player. hint keys (all optional): pos (the
    position Riot assigned), pref (lobby preference), spells, roles / champ_roles
    ({lane: share of their games}, overall / on this champion), classes."""
    sc = dict.fromkeys(SCOUT_LANES, 0.0)
    given = _scout_lane_norm(hint.get("pos"))
    if given:
        sc[given] += 20.0
    pref = _scout_lane_norm(hint.get("pref"))
    if pref:
        sc[pref] += 6.0
    spells = [int(x) for x in (hint.get("spells") or []) if x]
    if spells:
        if SMITE_SPELL_ID not in spells:
            sc["JUNGLE"] -= 8.0
        for sp in spells:
            for lane, w in _SCOUT_SPELL_LANE.get(sp, {}).items():
                sc[lane] += w
    for lane, f in (hint.get("roles") or {}).items():
        if lane in sc:
            sc[lane] += 4.0 * f
    for lane, f in (hint.get("champ_roles") or {}).items():
        if lane in sc:
            sc[lane] += 5.0 * f
    classes = hint.get("classes") or []
    if classes:
        for lane, w in _SCOUT_CLASS_LANE.get(classes[0], {}).items():
            sc[lane] += w
    return sc


def _scout_assign_lanes(hints):
    """One lane per player (a team of up to five), the share-out with the
    best total fit. [None, …] when nothing at all is known."""
    import itertools
    n = len(hints)
    if not n or n > 5:
        return [None] * n
    scores = [_scout_lane_scores(h) for h in hints]
    if not any(v for sc in scores for v in sc.values()):
        return [None] * n
    best = max(itertools.permutations(SCOUT_LANES, n),
               key=lambda perm: sum(scores[i][lane] for i, lane in enumerate(perm)))
    return list(best)


def _scout_role_shares(data, cid=0, champ_name=None):
    """({lane: share}, {lane: share on this champion}) from a player's client
    history (full weight) and op.gg games (half weight)."""
    data = data or {}
    roles, croles = {}, {}
    tot = ctot = 0.0
    norm = lambda s: _re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    for d in data.get("deep") or []:
        lane = d.get("role")
        if lane in SCOUT_LANES:
            roles[lane] = roles.get(lane, 0) + 1.0
            tot += 1.0
            if cid and int(d.get("champ_id") or 0) == int(cid):
                croles[lane] = croles.get(lane, 0) + 1.0
                ctot += 1.0
    for g in data.get("games") or []:
        lane = _scout_lane_norm(g.get("pos"))
        if lane:
            roles[lane] = roles.get(lane, 0) + 0.5
            tot += 0.5
            if champ_name and norm(g.get("champ")) == norm(champ_name):
                croles[lane] = croles.get(lane, 0) + 0.5
                ctot += 0.5
    roles = {k: v / tot for k, v in roles.items()} if tot else {}
    # one game on a champion isn't a habit — scale the share by sample size
    trust = min(1.0, ctot / 3.0)
    croles = {k: trust * v / ctot for k, v in croles.items()} if ctot else {}
    return roles, croles


_SCOUT_TIERS = ("IRON", "BRONZE", "SILVER", "GOLD", "PLATINUM", "EMERALD",
                "DIAMOND", "MASTER", "GRANDMASTER", "CHALLENGER")
_SCOUT_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV"}


def _scout_avg_rank(profs):
    """'avg Gold II' over the ranked players among `profs` ('' if none)."""
    vals = []
    for prof in profs:
        tier = str((prof or {}).get("tier") or "").upper()
        if tier not in _SCOUT_TIERS:
            continue
        i = _SCOUT_TIERS.index(tier)
        if i >= 7:                                  # Master+ has no divisions
            vals.append(28 + (i - 7) * 2)
            continue
        div = prof.get("division")
        try:
            div = int(div)
        except (TypeError, ValueError):
            div = {v: k for k, v in _SCOUT_ROMAN.items()}.get(str(div).upper(), 4)
        vals.append(i * 4 + (4 - max(1, min(4, div))))
    if not vals:
        return ""
    v = round(sum(vals) / len(vals))
    if v >= 28:
        label = _SCOUT_TIERS[min(9, 7 + (v - 28) // 2)].title()
    else:
        label = f"{_SCOUT_TIERS[v // 4].title()} {_SCOUT_ROMAN[4 - v % 4]}"
    return f"avg {label}"


def _scout_pool(data, ddragon=None, limit=4):
    """[{cid, name, wr, games}] — the season pool from op.gg, or the recent
    games when there's no season data."""
    prof, games = (data or {}).get("prof") or {}, (data or {}).get("games") or []
    out = []

    def cid_of(name, fallback=0):
        try:
            return int((ddragon.find_id_fuzzy(name) if ddragon and name else None)
                       or fallback or 0)
        except Exception:
            return int(fallback or 0)
    for c in (prof.get("pool") or [])[:limit]:
        nm = c.get("name") or ""
        cid = cid_of(nm, c.get("id"))
        if not nm and cid and ddragon:
            nm = ddragon.name(cid)
        total = int(c.get("play") or 0)
        if total:
            out.append({"cid": cid, "name": nm, "games": total,
                        "wr": round(c.get("win", 0) / total, 3)})
    if not out and games:
        agg: dict = {}
        for g in games:
            if g.get("champ"):
                gw = agg.setdefault(g["champ"], [0, 0])
                gw[0] += 1
                gw[1] += 1 if g.get("result") == "WIN" else 0
        for nm, (n, w) in sorted(agg.items(), key=lambda kv: -kv[1][0])[:limit]:
            out.append({"cid": cid_of(nm), "name": nm, "games": n,
                        "wr": round(w / max(1, n), 3)})
    return out


def _scout_rank_model(prof):
    """{tier, label, lp, sub, sub_short} for the card's rank corner."""
    prof = prof or {}
    if not prof:
        return {}
    tier = str(prof.get("tier") or "").upper()
    w, l = int(prof.get("wins") or 0), int(prof.get("losses") or 0)
    if tier:
        short = {"PLATINUM": "Plat", "GRANDMASTER": "GM"}
        div = prof.get("division")
        if isinstance(div, int) or str(div).isdigit():
            div = _SCOUT_ROMAN.get(int(div), str(div))
        show_div = div not in (None, "", 0, "0") and (
            tier not in _SCOUT_TIERS or _SCOUT_TIERS.index(tier) < 7)
        label = short.get(tier, tier.title()) + (f" {div}" if show_div else "")
        lp = f"{prof['lp']} LP" if prof.get("lp") is not None else ""
        sub = f"{w / max(1, w + l):.0%} WR · {w + l} games" if w + l else ""
        q = prof.get("queue", "")
        if q and q != "Solo":
            sub = (sub + f" · {q}") if sub else q
        short_sub = f"{w / max(1, w + l):.0%} WR · {w + l}g" if w + l else ""
        return {"tier": tier, "label": label, "lp": lp, "sub": sub,
                "sub_short": short_sub}
    lvl = prof.get("level")
    lv = f"level {lvl}" if lvl else ""
    return {"tier": "", "label": "Unranked", "lp": "", "sub": lv, "sub_short": lv}


_SCOUT_LANE_NAME = {"TOP": "Top", "JUNGLE": "Jungle", "MIDDLE": "Mid",
                    "BOTTOM": "Bot", "UTILITY": "Support"}
SCOUT_BASIS_MIN = 4          # games on the champion / in the lane to judge by them


def _scout_basis(ds, champ_id=0, champ_name="", lane=None):
    """The games that describe how they'll play this game: those on the
    champion they have (≥ SCOUT_BASIS_MIN), else those in the lane they're in,
    else all of them. (games, short label for the tile, 'as support' / 'on Lux'
    for the reasons, a sentence for the hover box; '' labels = all games)."""
    ds = [d for d in (ds or []) if d]
    champ = [d for d in ds if champ_id and int(d.get("champ_id") or 0) == int(champ_id)]
    name = champ_name or "this champion"
    if len(champ) >= SCOUT_BASIS_MIN:
        some = (f"their {len(champ)} games on {name} out of the last {len(ds)}"
                if len(champ) < len(ds) else f"their last {len(ds)} games, all on {name}")
        return (champ, f"{len(champ)} on {name}", f"on {name}",
                f"Their numbers and tags here come from {some}, so they show how "
                f"they play it.")
    word = _SCOUT_LANE_NAME.get(lane)
    in_lane = [d for d in ds if lane and d.get("role") == lane]
    if word and len(in_lane) >= SCOUT_BASIS_MIN:
        return (in_lane, f"{len(in_lane)} as {word}", f"as {word.lower()}",
                f"Their numbers and tags here come from "
                + (f"their {len(in_lane)} games as {word.lower()} out of the last {len(ds)}"
                   if len(in_lane) < len(ds) else
                   f"their last {len(ds)} games, all as {word.lower()}")
                + f", compared with what is normal for {word.lower()}.")
    return ds, "", "", ""


def _scout_off_role(ds, lane):
    """An 'Off-role' weak-spot tag when they're in a lane they rarely play."""
    ds = [d for d in (ds or []) if d]
    word = _SCOUT_LANE_NAME.get(lane)
    if not word or len(ds) < 6:
        return None
    mine = sum(1 for d in ds if d.get("role") == lane)
    if mine / len(ds) > 0.2:
        return None
    usual = _scout_main_role(ds)
    usual_w = _SCOUT_LANE_NAME.get(usual, "").lower()
    return (_why(f"🔀 Off-role ({mine} of {len(ds)} games as {word.lower()})",
                 f"Only {mine} of their last {len(ds)} games "
                 f"{'was' if mine == 1 else 'were'} as {word.lower()}"
                 + (f"; they mostly play {usual_w}." if usual_w else ".")), RED)


def _scout_ago(ms, now_ms):
    days = (now_ms - ms) / 86_400_000
    if days < 1:
        return "today"
    if days < 2:
        return "yesterday"
    if days < 14:
        return f"{int(days)} days ago"
    if days < 60:
        return f"{int(days // 7)} weeks ago"
    if days < 365:
        return f"{int(days // 30)} months ago"
    return "over a year ago"


def _scout_wl(w, l):
    return (f"{w} win{'' if w == 1 else 's'}, "
            f"{l} loss{'' if l == 1 else 'es'}")


def _scout_short_pts(n):
    return f"{n / 1e6:.1f}M" if n >= 1_000_000 else (f"{round(n / 1000)}k" if n >= 1000 else str(n))


def _scout_on_champ(cid, name, mastery=None, hist=None, season=None, now_ms=None):
    """How good they are on the champion they have: a verdict and the numbers
    behind it, each with a sentence for the hover box. `mastery` = the
    _scout_mastery_map (None = not read yet), `hist` = _mh_light records of
    their recent games (None = not read yet), `season` = op.gg's ranked
    record on it this season ({play, win}) or None. None when there is
    nothing to say yet."""
    if not cid or (mastery is None and hist is None):
        return None
    name = name or "this champion"
    now_ms = now_ms or int(time.time() * 1000)
    m = (mastery or {}).get(int(cid))
    pts = m["points"] if m else 0
    hist = [h for h in (hist or []) if h]
    mine = [h for h in hist if h.get("cid") == int(cid)]
    rest = [h for h in hist if h.get("cid") != int(cid)]
    n, N = len(mine), len(hist)
    last_ms = max([m["last"] if m else 0] + [h.get("when") or 0 for h in mine])
    of_n = f"{n} of their last {N} games" if N else ""
    mast = (f"Mastery level {m['level']} with {pts:,} points on {name}" if m else
            (f"No mastery on {name}" if mastery is not None else ""))

    if N >= 10 and n >= 10 and n / N >= 0.5:
        verdict, mood = "One-trick", "good"
    elif (N and n >= 5 and n / N >= 0.2) or pts >= 300_000:
        verdict, mood = "Main", "good"
    elif pts >= 100_000 or n >= 8:
        verdict, mood = "Experienced", "good"
    elif pts >= 25_000 or n >= 3:
        verdict, mood = "Some games", None
    elif mastery is not None and not m and n == 0:
        verdict, mood = "First time", "bad"
    else:
        verdict, mood = "New to it", "bad"
    parts = [p for p in (mast, (f"{of_n} were on it" if N else "")) if p]
    why = "; ".join(parts) + "." if parts else ""
    if verdict == "First time":
        why += " This looks like their first time playing it."
    out = {"title": f"ON {name.upper()}", "name": name,
           "verdict": [verdict, mood, why], "items": []}
    items = out["items"]

    def wr(hs):
        return sum(1 for h in hs if h.get("win")) / len(hs) if hs else 0.0

    def kda(hs):
        return sum(h.get("k", 0) + h.get("a", 0) for h in hs) / max(1, sum(h.get("d", 0) for h in hs))

    if m:
        items.append(["Mastery", f"{m['level']} · {_scout_short_pts(pts)}", None,
                      mast + (f"; last played {_scout_ago(m['last'], now_ms)}." if m.get("last") else ".")])
    if N:
        items.append(["Games", f"{n} of {N}", None,
                      f"{of_n} (Summoner's Rift) were on {name}."])
    if n >= 3:
        w, rw = wr(mine), wr(rest)
        wins = sum(1 for h in mine if h.get("win"))
        good = n >= 5 and w >= 0.55 and (not rest or w >= rw + 0.05)
        bad = n >= 5 and w <= 0.45 and (not rest or w <= rw - 0.05)
        items.append(["WR", f"{w:.0%}", "good" if good else ("bad" if bad else None),
                      f"{_scout_wl(wins, n - wins)} on {name} in their last {N} games"
                      + (f"; {rw:.0%} on their other champions." if rest else ".")])
        k, rk = kda(mine), kda(rest)
        good = n >= 5 and rest and k >= rk * 1.25
        bad = n >= 5 and rest and k <= rk * 0.75
        items.append(["KDA", f"{k:.1f}", "good" if good else ("bad" if bad else None),
                      f"KDA {k:.1f} on {name} over {n} games"
                      + (f"; {rk:.1f} on their other champions." if rest else ".")])
    if season and int(season.get("play") or 0) > 0:
        sp, sw = int(season["play"]), int(season.get("win") or 0)
        swr = sw / sp
        items.append(["Ranked", f"{sp}g {swr:.0%}",
                      ("good" if swr >= 0.55 else ("bad" if swr < 0.45 else None)) if sp >= 5 else None,
                      f"This season in ranked (op.gg): {_scout_wl(sw, sp - sw)} on {name}."])
    if last_ms and (now_ms - last_ms) > 30 * 86_400_000 and verdict not in ("First time",):
        items.append(["Last", _scout_ago(last_ms, now_ms), "bad",
                      f"They last played {name} {_scout_ago(last_ms, now_ms)}: they may be rusty on it."])
    return out


# ── Pick suggestions (champ select) ──────────────────────────────────────────
# 2026-12-12: "During pick/ban phase, I want suggestions in the scouting tab for
# what I should pick based on what our team has and what the enemy team has."
# Everything is in win-rate points so the parts add up and each one can be
# shown on its own: how strong the champion is in your role this patch, how it
# does against the enemy in your lane, your own record on it, how it pairs with
# your allies' picks, and what your team's damage / frontline is missing.
# Data: op.gg (lane meta, matchup tables, ally synergies, damage types) and
# your own games from the client. Pure functions; the App fetches the data.
DRAFT_POSITIONS = ("top", "jungle", "mid", "adc", "support")
DRAFT_POS_LABEL = {"top": "Top", "jungle": "Jungle", "mid": "Mid", "adc": "Bot",
                   "support": "Support"}
_DRAFT_LANE_POS = {"TOP": "top", "JUNGLE": "jungle", "MIDDLE": "mid",
                   "BOTTOM": "adc", "UTILITY": "support"}
DRAFT_MAX_CANDIDATES = 8      # champions scored per champ select
DRAFT_SHOW = 4                # suggestions on the page
DRAFT_ROLE_MIN = 0.10         # a champion counts for a role at ≥10 % of its games there


def _draft_pos(p) -> str:
    """LCU assignedPosition / scouting lane / op.gg name → op.gg position."""
    p = str(p or "").strip()
    if p.lower() in DRAFT_POSITIONS:
        return p.lower()
    return OPGG_POSITION.get(p.lower()) or _DRAFT_LANE_POS.get(p.upper(), "")


def _draft_parse_meta(rec, ddragon=None):
    """lol_list_lane_meta_champions (parsed record) → {pos: {cid: {rr, wr,
    tier, play}}}: what share of each champion's games are in that role, and
    its win rate there this patch."""
    out = {p: {} for p in DRAFT_POSITIONS}
    pos = (((rec or {}).get("data") or {}).get("positions")) or {}
    for p in DRAFT_POSITIONS:
        for row in pos.get(p) or []:
            if not isinstance(row, dict):
                continue
            name = row.get("champion") or ""
            try:
                cid = int((ddragon.find_id_fuzzy(name) if ddragon else 0) or 0)
            except Exception:
                cid = 0
            if not cid:
                continue
            out[p][cid] = {"rr": float(row.get("role_rate") or 0),
                           "wr": float(row.get("win_rate") or 0.5),
                           "tier": int(row.get("tier") or 0),
                           "play": int(row.get("play") or 0)}
    return out


def _role_from_lists(cid, role_cfg):
    """The role whose pick list has this champion highest (earliest), or ""
    — the tool's own lists say where you play it."""
    best = None
    for i, role in enumerate(ROLES):
        picks = [int(c) for c in ((role_cfg or {}).get(role) or {}).get("picks") or []]
        if int(cid) in picks:
            rank = (picks.index(int(cid)), i)
            if best is None or rank < best[0]:
                best = (rank, role)
    return best[1] if best else ""


def _role_from_meta(cid, meta):
    """The role this champion is played in most this patch (op.gg lane meta,
    {op.gg position: {cid: {rr}}}), as a client role key, or ""."""
    lcu_of = {v: k for k, v in OPGG_POSITION.items()}
    best = max(((rows.get(int(cid)) or {}).get("rr", 0.0), pos)
               for pos, rows in (meta or {}).items()) if meta else (0.0, "")
    return lcu_of.get(best[1], "") if best[0] > 0 else ""


def _draft_parse_guide(j, pos=""):
    """lol_get_lane_matchup_guide (JSON) → {"wr": win rate in `pos`, "vs":
    {opponent id: (games, wins)}, "games", "wins", "adv", "tip"}.
    `vs` is op.gg's small high-rank matchup table (opponents with ~30+
    games). games / wins are THIS matchup's own sample, read from the build
    data (every game of it picks summoner spells) — 10-20× bigger, and there
    for matchups the table skips (2026-12-12: Gangplank vs Renekton, 714
    games, not in the table). A mirror match has no sample (0 games). `adv` =
    op.gg's lane-advantage call (a champion name or "EVEN"), `tip` = its
    advice for playing against the opponent."""
    d = (j or {}).get("data") or {}
    wr = None
    want = {"mid": "MID", "adc": "ADC", "support": "SUPPORT"}.get(pos, str(pos).upper())
    rows = ((d.get("summary") or {}).get("positions")) or []
    rows = sorted(rows, key=lambda r: str((r or {}).get("name") or "").upper() != want)
    for row in rows:
        st = (row or {}).get("stats") or {}
        if st.get("win_rate") is not None:
            wr = float(st["win_rate"])
            break
    if wr is None:
        wr = float((((d.get("summary") or {}).get("average_stats")) or {}).get("win_rate") or 0.5)
    vs = {}
    for c in d.get("counters") or []:
        try:
            vs[int(c["champion_id"])] = (int(c.get("play") or 0), int(c.get("win") or 0))
        except (TypeError, ValueError, KeyError):
            continue
    sp = [x for x in d.get("summoner_spells") or [] if isinstance(x, dict)]
    return {"wr": wr, "vs": vs,
            "games": sum(int(x.get("play") or 0) for x in sp),
            "wins": sum(int(x.get("win") or 0) for x in sp),
            "adv": str(d.get("lane_advantage_champion") or ""),
            "tip": str(d.get("opponent_champion_tip") or "")}


def _draft_opponent(state, meta, name_of=None):
    """The enemy in your lane: their assigned lane if the client shows it,
    else the likeliest from role rates. {cid, name, sure, rr} or None."""
    name_of = name_of or (lambda c: f"Champion {c}")
    pos = state.get("pos") or ""
    enemies = [e for e in state.get("enemies") or [] if int(e.get("cid") or 0)]
    lanes = _draft_guess_lanes([e["cid"] for e in enemies], meta,
                               {e["cid"]: e.get("pos") for e in enemies if e.get("pos")})
    for e in enemies:
        if lanes.get(e["cid"]) == pos:
            rr = ((meta or {}).get(pos) or {}).get(e["cid"], {}).get("rr", 0.0)
            return {"cid": e["cid"], "name": name_of(e["cid"]),
                    "sure": bool(e.get("pos")) or rr >= 0.5, "rr": rr}
    return None


def _draft_guess_lanes(cids, meta, fixed=None):
    """{cid: pos} — the most likely lane for each champion on one team, from
    how often each champion plays each role (meta rr). `fixed` = {cid: pos}
    already known (assignedPosition); those lanes are taken. Tries every
    assignment (5! at most)."""
    import itertools
    import math
    fixed = {int(c): p for c, p in (fixed or {}).items() if p in DRAFT_POSITIONS}
    out = dict(fixed)
    free = [p for p in DRAFT_POSITIONS if p not in fixed.values()]
    rest = [int(c) for c in cids if int(c) and int(c) not in fixed][:len(free)]
    if not rest:
        return out
    rr = lambda c, p: max(0.003, ((meta or {}).get(p) or {}).get(c, {}).get("rr", 0.0))
    best, best_s = None, -1e9
    for perm in itertools.permutations(free, len(rest)):
        sc = sum(math.log(rr(c, p)) for c, p in zip(rest, perm))
        if sc > best_s:
            best, best_s = perm, sc
    out.update(zip(rest, best))
    return out


def _draft_my_record(cid, mine):
    """(games, wins, mastery points) on a champion from your own scouting
    entry (last ~100 games + mastery)."""
    mine = mine or {}
    hist = [h for h in (mine.get("hist") or []) if int(h.get("cid") or 0) == int(cid)]
    m = (mine.get("mastery") or {}).get(int(cid)) or {}
    return len(hist), sum(1 for h in hist if h.get("win")), int(m.get("points") or 0)


def _draft_candidates(pos, picks=(), mine=None, meta=None, pickable=None,
                      taken=(), hover=0, limit=DRAFT_MAX_CANDIDATES):
    """The champions worth scoring for you in `pos`, best guesses first: your
    current hover, your Pick Priority list for the role, then the champions
    you actually play that are played in this role (≥10 % of their games),
    then — only if that leaves fewer than four — the role's strongest
    champions this patch. Banned, taken and unowned champions are left out
    (`pickable` None = not known, keep all)."""
    taken = {int(c) for c in taken or ()}
    role = (meta or {}).get(pos) or {}
    ok = lambda c: (c and c not in taken
                    and (pickable is None or c in pickable))
    out = []

    def add(c):
        c = int(c or 0)
        if ok(c) and c not in out:
            out.append(c)
    add(hover)
    for c in picks or ():
        add(c)
    mine = mine or {}
    played = {}
    for h in mine.get("hist") or []:
        c = int(h.get("cid") or 0)
        played[c] = played.get(c, 0) + 1
    for c, m in (mine.get("mastery") or {}).items():
        played.setdefault(int(c), 0)
    in_role = [c for c in played
               if role.get(c, {}).get("rr", 0) >= DRAFT_ROLE_MIN]
    pts = lambda c: int(((mine.get("mastery") or {}).get(c) or {}).get("points") or 0)
    in_role.sort(key=lambda c: (-played[c], -pts(c)))
    for c in in_role:
        if played[c] >= 2 or pts(c) >= 20_000:
            add(c)
    if len(out) < 4:
        strong = sorted((c for c, v in role.items() if v.get("rr", 0) >= 0.3),
                        key=lambda c: (role[c].get("tier") or 9, -role[c].get("wr", 0)))
        for c in strong:
            if len(out) >= 4:
                break
            add(c)
    return out[:limit]


def _draft_comp(allies, dmg, tags_of):
    """(AD count, AP count, has frontline) for the allies already picked."""
    ad = ap = 0
    front = False
    for a in allies:
        t = dmg.get(a["cid"])
        ad += t == "AD"
        ap += t == "AP"
        front = front or "Tank" in (tags_of(a["cid"]) or [])
    return ad, ap, front


def _draft_suggest(state, data, mine=None, name_of=None, tags_of=None, n=DRAFT_SHOW):
    """Score the candidate picks. `state` (from the champ-select session):
        pos, hover, picks (Pick Priority ids), allies [{cid, pos}], enemies
        [{cid, pos}], taken, pickable, cands (ids to score).
    `data` (fetched): meta (see _draft_parse_meta), champ {(cid, pos):
        _draft_parse_guide()}, match {(cid, opponent cid, pos): the same, for
        that matchup}, dmg {cid: "AD"|"AP"|"BOTH"}, syn {(ally cid,
        ally pos, your pos): {candidate cid: (games, win rate)}}.
    Returns {pos, opp: {cid, name, sure, rr} | None, items: [{cid, name,
    score, parts: [[label, delta, why]], hover}], pending: n not loaded yet}."""
    name_of = name_of or (lambda c: f"Champion {c}")
    tags_of = tags_of or (lambda c: [])
    pos = state.get("pos") or ""
    meta = data.get("meta") or {}
    champ = data.get("champ") or {}
    dmg = data.get("dmg") or {}
    syn = data.get("syn") or {}
    role = meta.get(pos) or {}

    opp = _draft_opponent(state, meta, name_of)
    match = data.get("match") or {}
    allies = [a for a in state.get("allies") or [] if int(a.get("cid") or 0)]
    ally_lanes = _draft_guess_lanes([a["cid"] for a in allies], meta,
                                    {a["cid"]: a.get("pos") for a in allies if a.get("pos")})
    ad, ap, front = _draft_comp(allies, dmg, tags_of)

    items, pending, loading = [], 0, 0
    for cid in state.get("cands") or []:
        cd = champ.get((cid, pos))
        if cd is None:
            pending += 1
            continue
        nm = name_of(cid)
        parts = []
        # 1 · strength in this role this patch
        rwr = float(cd.get("wr") or role.get(cid, {}).get("wr") or 0.5)
        parts.append(["Patch", (rwr - 0.5) * 100,
                      f"{nm} wins {rwr:.1%} of games as {DRAFT_POS_LABEL.get(pos, pos)} this patch (op.gg)."])
        # 2 · the lane matchup
        tip = ""
        if opp:
            mu = match.get((cid, opp["cid"], pos))
            who = opp["name"] + ("" if opp["sure"] else f" (probably {DRAFT_POS_LABEL.get(pos, pos)})")
            g, w = (mu or {}).get("games", 0), (mu or {}).get("wins", 0)
            if g < 30:
                g, w = (cd.get("vs") or {}).get(opp["cid"], (0, 0))
            if mu is None and not g:
                loading += 1
                parts.append(["Lane", 0.0, f"Loading {nm} against {who}…"])
            elif g:
                k = 40
                wr = (w + k * rwr) / (g + k)
                adv = (mu or {}).get("adv") or ""
                call = ("" if not adv else " op.gg calls the lane even." if adv.upper() == "EVEN"
                        else f" op.gg says {adv} has the upper hand in lane.")
                parts.append(["Lane", (wr - rwr) * 100,
                              f"{nm} wins {w / g:.0%} against {who} over {g:,} games, "
                              f"{rwr:.0%} against everyone (op.gg).{call}"])
                tip = (mu or {}).get("tip") or ""
            else:
                parts.append(["Lane", 0.0, f"Not enough games of {nm} against {who} to judge."])
        # 3 · you on it
        gm, wn, pts = _draft_my_record(cid, mine)
        n_eff = max(gm, 20 if pts >= 200_000 else 12 if pts >= 100_000
                    else 6 if pts >= 50_000 else 3 if pts >= 20_000 else 0)
        exp = (-5.0 if n_eff == 0 else -3.0 if n_eff < 3 else -1.0 if n_eff < 8
               else 0.0 if n_eff < 20 else 1.5)
        form = 0.0
        if gm >= 3:
            # your win rate on it, pulled toward 50 % — a few games say little
            form = max(-4.0, min(4.0, ((wn + 5) / (gm + 10) - 0.5) * 40))
        bits = []
        if gm:
            bits.append(f"{_scout_wl(wn, gm - wn)} in your last games")
        if pts:
            bits.append(f"mastery {_scout_short_pts(pts)}")
        why = (f"You on {nm}: " + ", ".join(bits) + "." if bits
               else f"You haven't played {nm} recently.")
        parts.append(["You", exp + form, why])
        # 4 · with your allies
        sy, sy_why = 0.0, []
        for a in allies:
            ap_pos = ally_lanes.get(a["cid"]) or a.get("pos") or ""
            row = (syn.get((a["cid"], ap_pos, pos)) or {}).get(cid)
            if row and row[0] >= 30:
                d = max(-3.0, min(3.0, (row[1] - rwr) * 50))
                sy += d
                sy_why.append(f"with {name_of(a['cid'])} {row[1]:.0%} over {row[0]:,} games")
        if sy_why:
            parts.append(["Allies", max(-4.0, min(4.0, sy)),
                          f"{nm} " + "; ".join(sy_why) + " (op.gg)."])
        # 5 · what the team is missing
        t = dmg.get(cid)
        team, team_why = 0.0, []
        if len(allies) >= 2 and t in ("AD", "AP"):
            other = "AP" if t == "AD" else "AD"
            same_n, other_n = (ad, ap) if t == "AD" else (ap, ad)
            kind = {"AD": "physical", "AP": "magic"}
            if other_n >= 2 and same_n == 0:
                team += 2.5
                team_why.append(f"your team is all {kind[other]} damage so far; {nm} adds {kind[t]}")
            elif same_n >= 3 and other_n == 0:
                team -= 2.5
                resist = "armor" if t == "AD" else "magic resist"
                team_why.append(f"your team is already all {kind[t]} damage; one more "
                                f"lets the enemy just build {resist}")
            elif same_n >= 2 and other_n == 0:
                team -= 1.0
                team_why.append(f"your team leans {kind[t]} damage already")
        if len(allies) >= 2 and not front and "Tank" in (tags_of(cid) or []):
            team += 1.5
            team_why.append(f"no tank on your team yet; {nm} can be the frontline")
        if team_why:
            s_ = "; ".join(team_why)
            parts.append(["Team", team, s_[:1].upper() + s_[1:] + "."])
        score = sum(p[1] for p in parts)
        items.append({"cid": cid, "name": nm, "score": round(score, 2),
                      "parts": [[l, round(d, 2), w] for l, d, w in parts],
                      "hover": cid == int(state.get("hover") or 0), "tip": tip})
    items.sort(key=lambda e: -e["score"])
    shown = items[:n]
    hov = next((e for e in items if e["hover"]), None)
    if hov and hov not in shown and shown:
        shown[-1] = hov               # always show how your hover rates
    return {"pos": pos, "opp": opp, "items": shown, "pending": pending, "loading": loading}


def _scout_card_model(p, data, duo_tags=(), ddragon=None, *,
                      me=False, source="", lane=None):
    """Everything one Scouting card could show, as plain data for scout_paint,
    which picks how much of it fits the window (scout_paint.LEVELS). Equal
    models paint equal cards, so they double as the cache key."""
    c = {"name": p["name"], "tag": p.get("tag", ""), "ally": bool(p.get("ally")),
         "me": bool(me), "bot": bool(p.get("bot")), "lane": lane,
         "spells": [int(x) for x in (p.get("spells") or []) if x][:2]}
    cid = int(p.get("cid") or 0)
    if not cid and p.get("champ") and ddragon is not None:
        try:
            cid = int(ddragon.find_id_fuzzy(p["champ"]) or 0)
        except Exception:
            cid = 0
    pick = cid
    note = "hover" if (cid and source == "champ select" and not p.get("locked")) else ""
    if c["bot"]:
        c.update(state="bot", cid=cid, champ_note="")
        return c
    if data is None:
        c.update(state="fetching", cid=cid, champ_note=note)
        return c
    prof = data.get("prof") or {}
    pool = _scout_pool(data, ddragon, limit=5)
    if not cid and pool and pool[0].get("cid"):
        cid, note = pool[0]["cid"], "main"          # no pick yet: show their main
    deep = data.get("deep")
    ds = [d for d in (deep or []) if d]
    c.update(cid=cid, champ_note=note, rank=_scout_rank_model(prof), pool=pool,
             form=[bool(d.get("win")) for d in
                   sorted(ds, key=lambda d: d.get("when") or 0, reverse=True)],
             loading_deep=deep is None)
    # judged on the games on this champion / in this lane when there are
    # enough (champ select and in game only: a lobby has no picks yet)
    basis_ds, basis_tile, basis, basis_why = ds, "", "", ""
    cname = p.get("champ") or ""
    if not cname and cid and ddragon is not None:
        try:
            cname = ddragon.name(cid) or ""
        except Exception:
            cname = ""
    if source in ("champ select", "in game"):
        basis_ds, basis_tile, basis, basis_why = _scout_basis(ds, pick, cname, lane)
    # how good they are on the champion they have (or their main, in a lobby)
    hist = data.get("hist")
    if hist is None and deep is not None:
        hist = [{"cid": d.get("champ_id"), "win": d.get("win"), "k": d.get("k", 0),
                 "d": d.get("d", 0), "a": d.get("a", 0), "when": d.get("when") or 0}
                for d in ds]
    season = None
    if cid:
        norm = lambda s_: _re.sub(r"[^a-z0-9]", "", str(s_ or "").lower())
        for e in prof.get("pool_all") or prof.get("pool") or []:
            if int(e.get("id") or 0) == cid or (cname and norm(e.get("name")) == norm(cname)):
                season = e
                break
    line = _scout_on_champ(cid, cname, data.get("mastery"), hist, season)
    if line:
        c["champ_line"] = line
    # every tile; the painter shows as many as the card's size allows
    stats = [s for s in _scout_form_stats(basis_ds)
             if not s[0].startswith("LAST ")]          # the form squares say it
    c["stats"] = stats
    if basis_tile and stats:
        c["basis"] = [basis_tile, basis_why]
    tags = _scout_deep_tags(basis_ds, pick, basis, champ_digests=ds)
    if source in ("champ select", "in game") and len(ds) >= 4:
        off = _scout_off_role(ds, lane)
        if off:
            tags.insert(0, off)
    if prof or data.get("games"):
        tags += App._scout_tags(prof, data.get("games"), p.get("champ"),
                                deep=len(ds) >= 4)
    tags += list(duo_tags or [])
    # a plain-number tag that only repeats a tile carries that tile's label:
    # the painter drops it when the tile is on show (already coloured), and
    # keeps it on small cards that have no tiles. Trait tags never repeat one.
    tiles = {lab for lab, _v, _m in stats}
    tile_of = {g: lab for lab, gs in _SCOUT_TILE_TAGS.items() if lab in tiles for g in gs}
    if c.get("champ_line"):
        tags = [tc for tc in tags if not str(tc[0]).startswith("📊")]
    groups = _scout_group_tags(tags)
    c["groups"] = {k: [[str(t), tile_of.get(t.split(" ", 1)[0]), getattr(t, "why", "")]
                       for t, _c in v]
                   for k, v in groups.items()}
    if not data.get("ok") and deep is not None and not ds:
        c["state"], c["msg"] = "failed", "Lookup failed (op.gg and client history)."
    else:
        c["state"] = "ready"
        if deep is not None and not any(c["groups"].values()):
            c["msg"] = "Nothing unusual — plays like a normal player for their role."
    return c


class _ScoutAssets:
    """Pictures for the painted Scouting page. Look-ups only read the disk,
    so the paint thread never waits on the network; a missing picture is
    queued for one background download and `on_ready` fires when a batch
    has landed, so the page repaints with it."""

    def __init__(self, ddragon, on_ready):
        self._dd, self._on_ready = ddragon, on_ready
        self._lock = threading.Lock()
        self._queue, self._tried = [], set()
        self._wake = threading.Event()
        self._thread = None

    def icon(self, cid):
        return self._get("icon", cid, self._dd.icon_file)

    def splash(self, cid):
        return self._get("splash", cid, self._dd.splash_file)

    def spell(self, sid):
        return self._get("spell", sid, self._dd.spell_icon_file)

    def retry(self):
        """Refresh: try pictures that failed to download again."""
        with self._lock:
            self._tried.clear()

    def _get(self, kind, ident, fn):
        try:
            ident = int(ident or 0)
            path = fn(ident, download=False) if ident else None
        except Exception:
            return None
        if path is None and ident and getattr(self._dd, "_version", None):
            with self._lock:
                if (kind, ident) not in self._tried:
                    self._tried.add((kind, ident))
                    self._queue.append((fn, ident))
                    if self._thread is None or not self._thread.is_alive():
                        self._thread = threading.Thread(target=self._run, daemon=True)
                        self._thread.start()
            self._wake.set()
        return path

    def _run(self):
        while True:
            self._wake.wait(30)
            self._wake.clear()
            got = False
            while True:
                with self._lock:
                    if not self._queue:
                        break
                    fn, ident = self._queue.pop(0)
                try:
                    got = bool(fn(ident)) or got
                except Exception:
                    pass
            if got:
                try:
                    self._on_ready()
                except Exception:
                    pass


# ── Automation engine ─────────────────────────────────────────────────────────
class AutoEngine:
    """Polls the LCU every 2 s and acts based on game flow phase."""

    POLL = 0.5  # seconds

    def __init__(self, lcu: LCU, cfg_fn, log_fn, ddragon=None, on_phase=None,
                 scout_bans_fn=None):
        self._lcu          = lcu
        self._cfg          = cfg_fn    # callable → dict
        self._log          = log_fn    # callable(str)
        self._dd           = ddragon   # DDragon, for champ-id → op.gg name
        self._on_phase     = on_phase  # callable(phase) — UI reacts to phase
        # callable(session) → (ban ids best first, {id: reason}, enemies still
        # being fetched) from the Scouting tab; used in SCOUT_BAN_QUEUES only
        self._scout_bans_fn = scout_bans_fn
        self._stop         = threading.Event()
        self._last_phase   = ""
        self._done_actions:  set  = set()
        self._action_start:  dict = {}   # aid → monotonic time when isInProgress first seen
        self._prepicked:     dict = {}   # aid → championId the TOOL last hovered
        self._tool_hovers:   dict = {}   # aid → set of every champ the TOOL has hovered
        self._user_pick:     dict = {}   # aid → championId the USER manually hovered
        self._pick_rejected: dict = {}   # aid → champs that became banned/taken
        self._ban_hovered:   dict = {}   # aid → championId hovered for ban (two-phase)
        self._ban_attempt:   dict = {}   # aid → monotonic time of FIRST hover attempt
        self._lock_sent:     set  = set() # aids we've sent a lock for (log once)
        self._runes_key      = None      # (champ_id, role) of last runes import
        self._items_key      = None      # (champ_id, role) of last item-set import
        self._last_role      = None      # assignedPosition seen last poll (detect swaps)
        self._queue_started     = False  # leader already started queue this lobby
        self._last_ready_status = None   # last "X/Y ready" string logged
        self._last_relay_poll   = 0.0    # throttle relay polling
        self._ready_count       = 0      # exposed to overlay
        self._present_count     = 0      # exposed to overlay
        self._party_size        = 0      # total members in lobby (1 = solo, >1 = in party)
        self._party_size_dec    = 0      # consecutive shrink-polls (hysteresis counter)
        self._champ_select_start = 0.0   # monotonic when champ select began
        self._i_am_ready        = False  # my own ready state (for relay heartbeat)
        self._accept_time       = None   # monotonic when ReadyCheck began
        self._accepted          = False  # already accepted this ready check
        self._accepted_invites: set   = set()   # invite IDs already accepted this session
        self._invite_seen:      dict  = {}      # invitationId → monotonic time first seen
        self._friends_cache:    set   = set()   # cached set of friend summoner IDs
        self._friends_ts:       float = 0.0     # monotonic time of last friends fetch
        self._others_ready_notified: bool = False
        self._sound_cancel: threading.Event = threading.Event()
        self.game_mode           = ""    # live session's LCU gameMode ("ARAM", "CLASSIC", "TFT", …)
        self.queue_id            = 0     # live session's queue id (450 = ARAM)
        self.map_id              = 0     # live session's map (12 = Howling Abyss)
        # ARAM champ select (bench mode) — see _handle_aram_select
        self._aram_initial       = None  # champion the client first dealt us
        self._aram_user_choice   = None  # champion the USER swapped to manually (respected)
        self._aram_tool_targets: set = set()  # champions the TOOL swapped/rerolled onto
        self._aram_pending       = 0.0   # monotonic until which the next champ change is ours
        self._aram_last_act      = 0.0   # monotonic of the last swap/reroll (throttle)
        self._aram_champ         = 0     # champion currently in hand
        self._aram_champ_since   = 0.0   # monotonic when it last changed (import settle)
        # Champ selects are told apart by the session's gameId. A dodge ends a
        # champ select early, and the next one reuses the same action ids, so
        # without this a missed phase change left the next select "already
        # done": no accept, no ban, no pick (2026-12-09, two PCs).
        self._cs_game_id = None          # gameId of the champ select being handled
        self._confirmed_cs_ids: set = set()   # gameIds gameflow itself called ChampSelect
        self._gf_said_cs = False         # gameflow (not the override) says ChampSelect
        self._stale_cs_logged = None     # gameId of a leftover session already logged

    def start(self):
        self._stop.clear()
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self):
        self._stop.set()

    # ── Polling loop ──────────────────────────────────────────────────────────
    def _loop(self):
        while not self._stop.is_set():
            try:
                self._tick()
            except requests.exceptions.ConnectionError:
                pass   # League client not running — expected, no need to log
            except Exception as exc:
                self._log(f"[error] {exc}")
            time.sleep(self.POLL)

    def _tick(self):
        cfg = self._cfg()

        # Invites must fire even when idle (no active session → 404 from session endpoint).
        rp = self._lcu.get("/lol-gameflow/v1/gameflow-phase")
        idle_phase = rp.json() if rp.status_code == 200 else ""
        if idle_phase in ("", "None", "Lobby") or rp.status_code != 200:
            self._handle_invites(cfg)

        r = self._lcu.get("/lol-gameflow/v1/session")
        if r.status_code != 200:
            # No active session — fall back to idle_phase so the overlay
            # updates correctly instead of staying stale as "Lobby" forever.
            phase = idle_phase if idle_phase else "None"
            self.game_mode, self.queue_id, self.map_id = "", 0, 0
        else:
            sj    = r.json()
            phase = sj.get("phase", "")
            # The session's queue tells us the mode (ARAM / CLASSIC / TFT …)
            # for free on every poll — the Builds tab and the build overlay
            # follow it, and the ARAM handler uses it as a second signal.
            q = (sj.get("gameData") or {}).get("queue") or {}
            self.game_mode = str(q.get("gameMode") or "")
            try:
                self.queue_id = int(q.get("id") or 0)
            except (TypeError, ValueError):
                self.queue_id = 0
            try:
                self.map_id = int(q.get("mapId") or 0)
            except (TypeError, ValueError):
                self.map_id = 0

        # Definitive champ-select probe: BOTH gameflow endpoints have been seen
        # in the wild reporting 'Lobby' through an entire champ select, which
        # silently disabled prepick/ban/pick. The champ-select session endpoint
        # answering 200 IS champ select, no matter what gameflow claims.
        # Only when gameflow says Lobby/None (the lie seen in the wild): a
        # Matchmaking / ReadyCheck / in-game phase is never champ select. And a
        # champ select gameflow itself already reported is over once gameflow
        # moves on — after a dodge its session can linger, and overriding with
        # it pinned the tool in that dead champ select.
        self._gf_said_cs = (phase == "ChampSelect")
        if phase in ("Lobby", "None", ""):
            cs = self._lcu.get("/lol-champ-select/v1/session")
            if cs.status_code == 200:
                try:
                    gid = int((cs.json() or {}).get("gameId") or 0)
                except (TypeError, ValueError, AttributeError):
                    gid = 0
                if gid and gid in self._confirmed_cs_ids:
                    if self._stale_cs_logged != gid:
                        self._stale_cs_logged = gid
                        _dbg(f"[phase] gameflow says {phase!r}; the champ-select "
                             f"session still answers but game {gid} already "
                             f"ended (dodge) — trusting gameflow")
                else:
                    _dbg(f"[phase] gameflow says {phase!r} but the champ-select "
                         f"session is live — overriding to ChampSelect")
                    phase = "ChampSelect"

        # Trace the raw phase sources (on change only) so a stuck or lying
        # endpoint is visible in debug.log instead of silently doing nothing.
        _pk = f"{rp.status_code}:{idle_phase}|{r.status_code}|{phase}"
        if _pk != getattr(self, "_last_phase_sources", None):
            self._last_phase_sources = _pk
            _dbg(f"[phase] gameflow-phase={rp.status_code}:{idle_phase!r} "
                 f"session={r.status_code} resolved={phase!r}")

        if phase != self._last_phase:
            self._log(f"Phase → {phase}")
            prev_phase       = self._last_phase
            self._last_phase = phase
            # Reset the per-ready-check accept timer on any phase change.
            self._accept_time = None
            self._accepted = False
            if self._on_phase:
                self._on_phase(phase)   # UI: grey the Ready Up button in champ select
            if phase == "ChampSelect":
                self._reset_champ_select_state()
                self._log_champ_select_debug()
            if phase == "Lobby":
                self._queue_started     = False
                self._last_ready_status = None
            # Match declined or missed: ReadyCheck → Lobby/Matchmaking means
            # the accept window closed without a game starting. Auto-unready so
            # the user doesn't stay locked in a ready state they can't undo.
            if prev_phase == "ReadyCheck" and phase in ("Lobby", "Matchmaking"):
                self._i_am_ready  = False
                self._ready_count = 0
                self._log("Match declined/missed — ready state cleared.")
            # Leaving lobby/matchmaking: immediately clear stale party_size so
            # the overlay doesn't linger while no lobby is active.
            if prev_phase in ("Lobby", "Matchmaking") and phase not in ("Lobby", "Matchmaking", "ReadyCheck"):
                self._party_size            = 0
                self._size_none_streak      = 0
                self._others_ready_notified = False
                self._sound_cancel.set()
                self._accepted_invites.clear()
                self._invite_seen.clear()

        # Auto accept — after the configured delay (default 0 = immediate)
        if cfg.get("autoAccept") and phase == "ReadyCheck" and not self._accepted:
            if self._accept_time is None:
                self._accept_time = time.monotonic()
            if (time.monotonic() - self._accept_time) * 1000 >= cfg.get("acceptDelay", 0):
                self._lcu.post("/lol-matchmaking/v1/ready-check/accept")
                self._accepted = True
                self._log("Auto-accepted match.")

        if phase == "ChampSelect":
            self._handle_champ_select(cfg)

        # Party ready check — tally ready state and (if leader) start the queue.
        # Runs during Matchmaking too so the leader can cancel if someone unreadies.
        if phase in ("Lobby", "Matchmaking"):
            self._handle_party_ready()

        # Invite handling already ran above for idle/lobby phases.

    def _reset_champ_select_state(self):
        """Forget everything done in the last champ select."""
        self._done_actions.clear()
        self._action_start.clear()
        self._prepicked.clear()
        self._tool_hovers.clear()
        self._user_pick.clear()
        self._pick_rejected.clear()
        self._ban_hovered.clear()
        self._ban_attempt.clear()
        self._lock_sent.clear()
        self._runes_key      = None
        self._items_key      = None
        self._last_role      = None
        self.__dict__.pop("_unassigned_roles", None)   # blind-pick roles: per champ select
        self._last_state_key = None   # force [tick] on first poll
        self._aram_initial      = None
        self._aram_user_choice  = None
        self._aram_tool_targets = set()
        self._aram_pending      = 0.0
        self._aram_last_act     = 0.0
        self._aram_champ        = 0
        self._aram_champ_since  = 0.0
        self._champ_select_start = time.monotonic()  # for pre-pick delay
        # A game started — the ready cycle is done; clear my ready state.
        self._i_am_ready = False
        self._cs_game_id = None

    # ── Diagnostics ───────────────────────────────────────────────────────────
    def _log_champ_select_debug(self):
        try:
            r = self._lcu.get("/lol-champ-select/v1/session")
            if r.status_code != 200:
                self._log(f"[debug] champ-select session HTTP {r.status_code}")
                return
            s = r.json()
            cell = s.get("localPlayerCellId", "?")
            team = s.get("myTeam", [])
            me = next((p for p in team if str(p.get("cellId", "")) == str(cell)), {})
            role = (me.get("assignedPosition") or "none").lower()
            actions_flat = [a for g in s.get("actions", []) for a in g
                            if str(a.get("actorCellId", "")) == str(cell)]
            action_summary = ", ".join(
                f"{a.get('type')}(id={a.get('id')} prog={a.get('isInProgress')})"
                for a in actions_flat
            ) or "none"
            self._log(
                f"[debug] cell={cell} role={role} "
                f"my_actions=[{action_summary}]"
            )
        except Exception as e:
            self._log(f"[debug] error: {e}")

    # ── Champion select ───────────────────────────────────────────────────────
    # Faithful port of Terevenen2/LOL-CLient-TOOL MainWindow.axaml.cs auto pick/ban.
    # Key mechanics taken from the reference:
    #   • A single PATCH carries the FULL action body and "completed": true/false —
    #     true commits a pick/ban, false just hovers (pre-pick). No /complete call.
    #   • Bans avoid champions already banned or in an ally's championPickIntent.
    #   • Picks remove champions already taken by allies/enemies from the playable
    #     pool before choosing.
    # Adapted for Python: the reference's blocking `await Task.Delay` is replaced by
    # non-blocking elapsed-time tracking so the poll thread is never stalled.
    def _handle_champ_select(self, cfg: dict):
        r = self._lcu.get("/lol-champ-select/v1/session")
        if r.status_code != 200:
            return
        session = r.json()
        try:
            gid = int(session.get("gameId") or 0)
        except (TypeError, ValueError):
            gid = 0
        if gid:
            if self._gf_said_cs:
                self._confirmed_cs_ids.add(gid)
            if self._cs_game_id is not None and gid != self._cs_game_id:
                self._log("New champ select (the last one ended early) — starting fresh.")
                self._reset_champ_select_state()
                self._champ_select_start = time.monotonic()
            self._cs_game_id = gid

        # ARAM (any bench lobby): no bans and no pick turns — the client deals
        # a champion and the bench is the only choice. The draft logic below
        # would find nothing to act on, but it must never touch a bench lobby,
        # so hand the whole session to the ARAM handler instead.
        if session.get("benchEnabled") or self.is_aram:
            self._handle_aram_select(cfg, session)
            return

        # ── bans + ally pick intents (reference: bans list + championPickIntent) ──
        bans: set = set()
        for bid in session.get("bans", {}).get("myTeamBans", []):
            if int(bid): bans.add(int(bid))
        for bid in session.get("bans", {}).get("theirTeamBans", []):
            if int(bid): bans.add(int(bid))
        # Draft queues with one-at-a-time bans (Ranked 5s, seen live
        # 2026-12-04) leave session.bans EMPTY all champ select: a finished
        # ban exists only as a completed ban action. Without this, a later
        # ban kept hovering a champion a teammate had already banned — the
        # client ignores that hover, so nothing showed and the turn was lost.
        for _grp in session.get("actions", []):
            for _act in _grp:
                if _act.get("type") == "ban" and _act.get("completed"):
                    _cid = int(_act.get("championId", 0) or 0)
                    if _cid:
                        bans.add(_cid)

        # A teammate's champion can surface in THREE places depending on lobby
        # type and moment: championPickIntent (declared intent), their pick
        # action's championId (live hover — collected below once my_cell is
        # known), or myTeam[].championId (seen in the wild: a human ally's
        # ban-phase hover appeared ONLY here, with pickIntent=0 — and the tool
        # banned their Ahri). All three feed the do-not-ban set.
        pick_intents: set = set()
        for p in session.get("myTeam", []):
            intent = int(p.get("championPickIntent", 0) or 0)
            if intent:
                pick_intents.add(intent)
            held = int(p.get("championId", 0) or 0)   # live hover or locked pick
            if held:
                pick_intents.add(held)

        # ── phase timer: how long until the current sub-phase ends ──
        _timer      = session.get("timer", {})
        time_left   = int(_timer.get("adjustedTimeLeftInPhase", 0) or 0)   # ms
        is_infinite = bool(_timer.get("isInfinite", False))
        # Champ-select sub-phase (PLANNING / BAN_PICK / FINALIZATION). During
        # PLANNING the LCU falsely reports ban actions as isInProgress and
        # SILENTLY IGNORES every ban write (204 no-op) — proven live: hover
        # PATCH, minimal PATCH, POST /complete and lock PATCH all no-op until
        # BAN_PICK actually starts. Ban handling must wait for the real phase.
        timer_phase = str(_timer.get("phase", "") or "")

        # ── locate our own cell ──
        local_cell_id = session.get("localPlayerCellId")
        if local_cell_id is None:
            return
        my_cell = str(local_cell_id)

        # A teammate's LIVE hover is carried on their pick ACTION's championId —
        # championPickIntent often stops updating once PLANNING ends, so reading
        # only the intent misses a teammate moving onto our ban target during
        # the ban phase (the tool would then ban their champion out from under
        # them). Include every pick action's champion: uncompleted = someone's
        # current hover, completed = already picked — neither may be banned.
        # (Our own hover counts too: never ban the champion we intend to pick.)
        # An ENEMY's uncompleted hover is the exception: the client only
        # refuses to ban an ally's intended pick, and when the enemy team is
        # visible (Ranked 5s) their hover is exactly what's worth banning.
        ally_cells = {str(p.get("cellId")) for p in session.get("myTeam", [])}
        for _grp in session.get("actions", []):
            for _act in _grp:
                if _act.get("type") == "pick":
                    _cid = int(_act.get("championId", 0) or 0)
                    if not _cid:
                        continue
                    is_ally = (str(_act.get("actorCellId")) in ally_cells
                               if ally_cells else bool(_act.get("isAllyAction", True)))
                    if _act.get("completed") or is_ally:
                        pick_intents.add(_cid)

        assigned_role = ""
        for p in session.get("myTeam", []):
            if str(p.get("cellId", "")) == my_cell:
                assigned_role = (p.get("assignedPosition") or "").lower()
                break

        # ── detect a role swap (position trade with a teammate) ──
        # The pre-pick / hover logic re-evaluates automatically when the new role's
        # best champion differs from what's hovered, and runes re-import is handled
        # by the (champ, role) key below — so we only log the change here. (We must
        # NOT clear _prepicked, or the existing hover would look like a user pick.)
        if assigned_role != self._last_role:
            if self._last_role is not None and assigned_role:
                self._log(
                    f"Role changed: {ROLE_LABEL.get(self._last_role, self._last_role)} → "
                    f"{ROLE_LABEL.get(assigned_role, assigned_role)} — re-evaluating."
                )
            self._last_role = assigned_role

        # ── champions already taken (removed from the playable pool, like the ref) ──
        # Duplicate-allowed champions (-3) never count as taken — an ally holding
        # one doesn't stop us from picking our own.
        taken: set = set()
        for p in session.get("myTeam", []):
            if str(p.get("cellId", "")) != my_cell:
                cid = int(p.get("championId", 0) or 0)
                if cid and cid not in DUP_ALLOWED_CHAMPS: taken.add(cid)
        for p in session.get("theirTeam", []):
            cid = int(p.get("championId", 0) or 0)
            if cid and cid not in DUP_ALLOWED_CHAMPS: taken.add(cid)

        # ── resolve role-based priority lists (this tool's own feature) ──
        role_cfg_map = cfg.get("roleChampions", {})
        if assigned_role in ROLES:
            role_key  = assigned_role
            pick_prio = [int(c) for c in role_cfg_map.get(role_key, {}).get("picks", [])]
            ban_prio  = [int(c) for c in role_cfg_map.get(role_key, {}).get("bans",  [])]
        else:
            role_key  = "fill"
            seen: set = set()
            pick_prio, ban_prio = [], []
            for rk in ROLES:
                for c in role_cfg_map.get(rk, {}).get("picks", []):
                    if int(c) not in seen:
                        pick_prio.append(int(c)); seen.add(int(c))
            seen.clear()
            for rk in ROLES:
                for c in role_cfg_map.get(rk, {}).get("bans", []):
                    if int(c) not in seen:
                        ban_prio.append(int(c)); seen.add(int(c))

        # Permabans always come first, regardless of role.
        perma = [int(c) for c in cfg.get("permaBans", [])]
        if perma:
            ban_prio = perma + [c for c in ban_prio if c not in set(perma)]

        # Ranked 5s: the enemy roster is visible, so bans follow the scouting
        # suggestions first (ahead of permabans) — they target what THESE
        # players actually play. Computed only while one of my bans is live.
        scout_mode = bool(cfg.get("autoBanScouting", True)
                          and self.queue_id in SCOUT_BAN_QUEUES
                          and self._scout_bans_fn is not None)
        scout_ids, scout_why, scout_pending = [], {}, 0
        if scout_mode and any(
                str(a.get("actorCellId", "")) == str(session.get("localPlayerCellId"))
                and a.get("type") == "ban" and a.get("isInProgress")
                and not a.get("completed")
                for g in session.get("actions", []) for a in g):
            try:
                scout_ids, scout_why, scout_pending = self._scout_bans_fn(session)
            except Exception as e:
                _dbg(f"[ban] scouting bans unavailable: {e}")
            if scout_ids:
                ban_prio = list(scout_ids) + [c for c in ban_prio
                                              if c not in set(scout_ids)]

        # Champions actually selectable this session (Practice Tool → all)
        playable = self._get_pickable_ids()
        # Reference removes already-taken champions from the playable pool.
        # Duplicate-allowed champions (-3) are always playable regardless of the
        # pickable list, bans, or an ally already having one.
        playable_now = (playable - taken - bans) | DUP_ALLOWED_CHAMPS

        # ── diagnostic: log only on state change ──
        _states = [
            f"{a.get('type')}(id={a.get('id')} champ={a.get('championId')} prog={a.get('isInProgress')} done={a.get('completed')})"
            for grp in session.get("actions", [])
            for a in grp
            if str(a.get("actorCellId", "")) == my_cell
        ]
        _key = f"{_states}|bans={sorted(bans)}|intent={sorted(pick_intents)}|t={time_left // 2000}|{timer_phase}"
        if _key != getattr(self, "_last_state_key", None):
            self._log(f"[tick] {_states}  bans={sorted(bans)}  t={time_left}ms inf={is_infinite} sub={timer_phase}")
            self._last_state_key = _key

        # ── champions an ally is CURRENTLY hovering for a ban ──────────────────
        # If an ally is hovering our intended ban champion at any time (no delay),
        # we move our ban to the next champion on the priority list — no point
        # double-banning, and they may be banning it for us.
        ally_banning: set = set()
        for _grp in session.get("actions", []):
            for _act in _grp:
                if str(_act.get("actorCellId", "")) == my_cell:
                    continue
                if (_act.get("type") == "ban" and _act.get("isInProgress")
                        and not _act.get("completed")):
                    _cid = int(_act.get("championId", 0) or 0)
                    if _cid:
                        ally_banning.add(_cid)

        # ── action loop (mirrors reference foreach actions → foreach team) ──
        for action_group in session.get("actions", []):
            for action in action_group:
                if str(action.get("actorCellId", "")) != my_cell:
                    continue

                aid         = int(action.get("id", -1))
                atype       = action.get("type", "")
                in_progress = bool(action.get("isInProgress", False))
                completed   = bool(action.get("completed", False))

                # An action only counts as done when the SESSION says so. A 204
                # from a lock PATCH is no proof — the LCU silently ignores ban
                # writes during PLANNING — so locks are re-sent every poll until
                # the session reflects completion, and done is recorded here.
                if completed:
                    self._done_actions.add(aid)

                # ── Detect a manual hover by the user on a pick action ──
                # A championId the TOOL never hovered (and that we haven't already
                # rejected as unavailable) means the user chose it themselves — that
                # champion takes priority and is what we lock in (works before and
                # during the pick phase).
                if atype == "pick" and aid not in self._done_actions:
                    cur      = int(action.get("championId", 0) or 0)
                    rejected = self._pick_rejected.get(aid, set())
                    ov       = self._user_pick.get(aid)
                    # The session has caught up with the tool's own current
                    # hover — older tool hovers can now only reappear through
                    # the user, so stop treating them as ours. Without this, a
                    # user switching back to a champion the tool once hovered
                    # would be ignored forever.
                    if cur and cur == self._prepicked.get(aid):
                        self._tool_hovers[aid] = {cur}
                    if cur and cur not in rejected:
                        if ov is not None and cur != ov:
                            # The user moved their hover off their earlier
                            # choice — always accept the NEW hover, even if
                            # it's a champion the tool hovered before (the
                            # tool never re-hovers while an override exists,
                            # so this change can only be the user's).
                            self._user_pick[aid] = cur
                            name = self._dd.name(cur) if self._dd else f"#{cur}"
                            self._log(f"You changed your hover to {name} — that's what will be locked.")
                        elif ov is None and cur not in self._tool_hovers.get(aid, set()):
                            self._user_pick[aid] = cur
                            name = self._dd.name(cur) if self._dd else f"#{cur}"
                            self._log(f"You hovered {name} — that's what will be locked.")

                    # If the user's hovered champion got banned or picked by someone
                    # else, drop it so picks fall back to the priority list. A
                    # duplicate-allowed champion (-3) is never dropped — lock it in.
                    ov = self._user_pick.get(aid)
                    if ov and ov not in playable_now and ov not in DUP_ALLOWED_CHAMPS:
                        self._pick_rejected.setdefault(aid, set()).add(ov)
                        self._user_pick.pop(aid, None)
                        name = self._dd.name(ov) if self._dd else f"#{ov}"
                        self._log(f"{name} was banned or taken — moving to the next option.")

                # ── PICK ── reference: isInProgress && type==pick && autoPick
                if (cfg.get("autoPick")
                        and atype == "pick"
                        and in_progress
                        and not completed
                        and aid not in self._done_actions):
                    override = self._user_pick.get(aid)
                    cur = int(action.get("championId", 0) or 0)
                    # A manual pick counts only while it's still playable — a banned
                    # or taken hover is dropped so we fall back to the priority list.
                    if override is not None and override not in playable_now:
                        override = None
                    if aid not in self._action_start:
                        self._action_start[aid] = time.monotonic()
                    if (time.monotonic() - self._action_start[aid]) * 1000 < min(cfg.get("pickDelay", 3000), 29000):
                        # Pre-hover the intended champion: the user's valid pick, else
                        # the top still-available champion on the priority list. Re-hover
                        # whenever the client isn't already showing it — so a banned
                        # hover is replaced by the next champion on the list.
                        if override is None:
                            champ = self._best(pick_prio, set(), playable_now)
                            if champ and cur != champ:
                                if self._commit_action(action, champ, complete=False):
                                    self._prepicked[aid] = champ
                                    self._tool_hovers.setdefault(aid, set()).add(champ)
                        continue
                    # Lock: the user's valid hover wins; otherwise the next available
                    # champion on the priority list (then the fallbacks below).
                    champ = override if override else self._best(pick_prio, set(), playable_now)
                    src   = "your pick" if override else ROLE_LABEL.get(role_key, role_key)
                    if not champ:
                        # Fallbacks so we never fail to lock (avoids a dodge):
                        #  1) whatever champion is hovered on the pick right now,
                        #  2) any still-pickable champion.
                        rej = self._pick_rejected.get(aid, set())
                        if cur and cur in playable_now and cur not in rej:
                            champ, src = cur, "current hover"
                        else:
                            pool = playable_now - rej - DUP_ALLOWED_CHAMPS
                            if 0 < len(pool) < 100_000:          # real pickable set
                                champ, src = min(pool), "fallback"
                    if champ:
                        ok = self._commit_action(action, champ, complete=True)
                        if ok and aid not in self._lock_sent:
                            self._lock_sent.add(aid)
                            self._log(f"Locked champion #{champ} ({src})")
                    else:
                        self._log(f"No available pick for {ROLE_LABEL.get(role_key, role_key)}. pick_prio={pick_prio}")

                # ── BAN ── two-phase: hover the champion first so the LCU registers
                # it, THEN complete on a later poll. A single championId+completed
                # PATCH is silently ignored for bans (champion was never hovered);
                # this mirrors why picks work — they're pre-hovered before locking.
                elif (cfg.get("autoBan")
                        and atype == "ban"
                        and in_progress
                        and not completed
                        and timer_phase != "PLANNING"
                        and aid not in self._done_actions):
                    # Never target a champion a teammate intends to pick
                    # (championPickIntent) or is hovering for a ban: the client
                    # REJECTS banning a teammate's intended pick with HTTP 400, so
                    # even permabans must yield — we fall through to the next
                    # priority instead of retrying a ban that can never lock.
                    unavail = bans | pick_intents | ally_banning

                    # Keep our current hover if it's still valid — don't oscillate
                    # back to a higher priority an ally merely moved off of. Only
                    # retarget when the current pick is taken or an ally is on it.
                    current = self._ban_hovered.get(aid)
                    # From scouting, always take the current best: bans are one
                    # at a time in Ranked 5s (no ally to oscillate against), and
                    # data for another enemy may land mid-turn and change it.
                    if current and current not in unavail and not scout_ids:
                        champ = current
                    else:
                        champ = self._best(ban_prio, unavail, set(range(1_000_000)))
                        if current and current != champ and current in ally_banning:
                            pname = self._dd.name(current) if self._dd else f"#{current}"
                            cname = (self._dd.name(champ) if self._dd else f"#{champ}") \
                                    if champ else "the next option"
                            self._log(f"Ally hovering {pname} for ban — switching to {cname}.")

                    cur = int(action.get("championId", 0) or 0)
                    # `isInProgress` can flip true well before the LCU actually
                    # echoes our hover back in the session (e.g. Practice Tool
                    # sits on isInProgress for many seconds before the ban turn
                    # is really live) — starting the delay clock right away burns
                    # the whole banDelay off-screen, so the eventual lock looks
                    # instant the moment a visible timer appears. The clock only
                    # starts once the hover is CONFIRMED (cur == champ).
                    delay_ms  = min(cfg.get("banDelay", 8000), 8000)
                    confirmed = bool(champ) and cur == champ and self._ban_hovered.get(aid) == champ
                    if confirmed:
                        if aid not in self._action_start:
                            self._action_start[aid] = time.monotonic()
                        elapsed = (time.monotonic() - self._action_start[aid]) * 1000
                    else:
                        self._action_start.pop(aid, None)
                        elapsed = 0
                    # Wall-clock safety net: if the LCU NEVER echoes our hover
                    # back (seen in the wild: 24 s of accepted-but-ignored hover
                    # PATCHes with a frozen phase timer), `confirmed` would stay
                    # False forever and the ban would never fire. Track when the
                    # ban turn first started and force the lock through once
                    # banDelay + a grace period has passed without confirmation.
                    if aid not in self._ban_attempt:
                        self._ban_attempt[aid] = time.monotonic()
                    attempt_ms = (time.monotonic() - self._ban_attempt[aid]) * 1000
                    # Ranked 5s: enemy stats still loading and nothing scored
                    # yet → hold the lock (the hover can still go up) rather
                    # than ban from the role list; the end-of-turn force below
                    # still guarantees a ban.
                    scout_wait = bool(scout_mode and not scout_ids and scout_pending)
                    stuck = (not confirmed) and bool(champ) and not scout_wait \
                        and attempt_ms >= delay_ms + 6000
                    # Lock once the ban delay has passed, or force it through if
                    # the ban timer is nearly up so we never miss the ban.
                    ready  = confirmed and elapsed >= delay_ms and not scout_wait
                    ending = (not is_infinite) and 0 < time_left <= 4000
                    # ── Debug dump: exact state driving the ban decision ──
                    _raw_bans = [
                        (str(a.get("actorCellId")), int(a.get("championId", 0) or 0),
                         bool(a.get("isInProgress")), bool(a.get("completed")))
                        for g in session.get("actions", []) for a in g
                        if a.get("type") == "ban"
                    ]
                    _dbg(f"[ban] aid={aid} champ={champ} current={current} "
                         f"cur(session)={cur} hovered={self._ban_hovered.get(aid)} confirmed={confirmed} "
                         f"elapsed={int(elapsed)}ms attempt={int(attempt_ms)}ms banDelay={delay_ms} "
                         f"ready={ready} ending={ending} stuck={stuck} time_left={time_left} inf={is_infinite}")
                    _dbg(f"[ban]   ban_prio={ban_prio} bans={sorted(bans)} "
                         f"pick_intents={sorted(pick_intents)} ally_banning={sorted(ally_banning)} "
                         f"unavail={sorted(unavail)}")
                    _dbg(f"[ban]   raw ban actions (cell,champ,inprog,done)={_raw_bans}")
                    _dbg("[ban]   myTeam (cell,champ,pickIntent,pos)=" + str([
                        (mb.get("cellId"), int(mb.get("championId", 0) or 0),
                         int(mb.get("championPickIntent", 0) or 0),
                         mb.get("assignedPosition", ""))
                        for mb in session.get("myTeam", [])
                    ]))
                    if not champ:
                        _dbg("[ban]   -> NO VALID CHAMP (nothing to ban)")
                        self._log(f"No valid ban for {ROLE_LABEL.get(role_key, role_key)}. Add champions to the ban list!")
                    elif not confirmed and not ending and not stuck:
                        # Phase 1 — (re)hover the target; the delay clock hasn't
                        # started yet since the LCU hasn't confirmed it.
                        _dbg(f"[ban]   -> HOVER {champ} (cur={cur} hovered={self._ban_hovered.get(aid)})")
                        if self._commit_action(action, champ, complete=False):
                            self._ban_hovered[aid] = champ
                            self._log(f"[debug] Ban hover: #{champ}  [{ROLE_LABEL.get(role_key, role_key)}]")
                    elif ready or ending or stuck:
                        # Phase 2 — lock it in. `ending` and `stuck` also force
                        # a lock attempt without a confirmed hover, so a ban is
                        # never missed if the LCU never echoes it back. The lock
                        # is re-sent every poll until the session shows the
                        # action completed — a 204 alone proves nothing.
                        _dbg(f"[ban]   -> LOCK {champ} (ready={ready} ending={ending} stuck={stuck})")
                        if self._commit_action(action, champ, complete=True) \
                                and aid not in self._lock_sent:
                            self._lock_sent.add(aid)
                            nm = self._dd.name(champ) if self._dd else f"#{champ}"
                            if champ in scout_why:
                                self._log(f"Banned {nm} (scouting — {scout_why[champ]})")
                            elif scout_mode:
                                self._log(f"Banned {nm} (no scouting data — "
                                          f"used your ban list)")
                            else:
                                self._log(f"Banned champion #{champ}")
                    else:
                        _dbg(f"[ban]   -> WAIT (hovered {champ}, {int(elapsed)}/{delay_ms}ms)")

                # ── PRE-PICK ── hover our intended champion before our turn (after
                # the pre-pick delay), unless the user has already hovered one.
                elif (cfg.get("autoPrePick")
                        and atype == "pick"
                        and not in_progress
                        and not completed
                        and aid not in self._done_actions
                        and aid not in self._user_pick
                        and (time.monotonic() - getattr(self, "_champ_select_start", 0))
                            * 1000 >= cfg.get("prePickDelay", 500)):
                    champ = self._best(pick_prio, set(), playable_now)
                    cur   = int(action.get("championId", 0) or 0)
                    if champ and cur != champ:
                        if self._commit_action(action, champ, complete=False):
                            self._prepicked[aid] = champ
                            self._tool_hovers.setdefault(aid, set()).add(champ)
                            self._log(f"Pre-pick hover: #{champ}  [{ROLE_LABEL.get(role_key, role_key)}]")

        # ── Post-lock imports — once our champion is locked in ──
        # Runes, spells and the item set are each toggled independently.
        # Keyed on (champion, role) so a position swap after locking re-imports
        # the correct meta data for the new role.
        locked = 0
        for grp in session.get("actions", []):
            for a in grp:
                if (str(a.get("actorCellId", "")) == my_cell
                        and a.get("type") == "pick"
                        and a.get("completed")):
                    locked = int(a.get("championId", 0) or 0)
        if locked and self._dd_ready():
            key = (locked, assigned_role)
            do_runes  = bool(cfg.get("autoRunes"))
            do_spells = bool(cfg.get("autoSpells"))
            if (do_runes or do_spells) and key != self._runes_key:
                self._runes_key = key
                threading.Thread(
                    target=self._import_runes_spells,
                    args=(locked, assigned_role, do_runes, do_spells),
                    daemon=True,
                ).start()
            if cfg.get("autoItems") and key != self._items_key:
                self._items_key = key
                threading.Thread(
                    target=self._import_item_set,
                    args=(locked, assigned_role),
                    daemon=True,
                ).start()

    # ── ARAM champion select ──────────────────────────────────────────────────
    # ARAM has no pick/ban turns: the client deals everyone a random champion
    # and the only choices are swapping with the bench (champions teammates
    # rolled away) or rerolling. The ARAM priority list (Champions → ARAM)
    # drives both:
    #   • swap whenever the bench holds a champion ranked above the one in hand
    #     (POST /lol-champ-select/v1/session/bench/swap/{championId});
    #   • reroll only when neither the champion in hand nor anything on the
    #     bench is on the list at all — a reroll is never spent on a roll that
    #     was already fine (POST /lol-champ-select/v1/session/my-selection/reroll).
    # A champion the USER swaps to by hand is respected: the tool stops
    # swapping and rerolling for the rest of that champ select. Runes, spells
    # and the item set import once the champion in hand has stayed put for a
    # few seconds, so a run of swaps doesn't hammer op.gg or the client.
    ARAM_ACT_GAP     = 1.5   # s between swaps/rerolls (the bench needs a beat to update)
    ARAM_IMPORT_WAIT = 3.0   # s a champion must stay in hand before imports fire

    @staticmethod
    def _aram_bench_ids(session: dict) -> list:
        """Bench champion ids from either LCU shape: benchChampions[{championId}]
        (current client) or benchChampionIds[int] (older builds)."""
        ids = []
        for b in session.get("benchChampions") or []:
            try:
                cid = int((b.get("championId") if isinstance(b, dict) else b) or 0)
            except (TypeError, ValueError):
                continue
            if cid:
                ids.append(cid)
        if not ids:
            for b in session.get("benchChampionIds") or []:
                try:
                    cid = int(b or 0)
                except (TypeError, ValueError):
                    continue
                if cid:
                    ids.append(cid)
        return ids

    @staticmethod
    def _aram_swap_target(priority: list, current: int, bench: list):
        """The bench champion to swap to — the highest-priority listed champion
        on the bench, and only if it outranks the champion in hand — or None."""
        rank = {int(c): i for i, c in enumerate(priority)}
        best_rank = rank.get(int(current or 0), len(priority))
        best = None
        for cid in bench:
            r = rank.get(int(cid))
            if r is not None and r < best_rank:
                best, best_rank = int(cid), r
        return best

    @staticmethod
    def _aram_should_reroll(priority: list, current: int, bench: list,
                            rerolls_remaining, allow=True) -> bool:
        """Reroll only when it can't make things worse: there is a list, rerolls
        are left, and neither the champion in hand nor any bench champion is
        on the list."""
        try:
            left = int(rerolls_remaining or 0)
        except (TypeError, ValueError):
            left = 0
        if not allow or not priority or left <= 0:
            return False
        wanted = {int(c) for c in priority}
        if int(current or 0) in wanted:
            return False
        return not any(int(c) in wanted for c in bench)

    def _handle_aram_select(self, cfg: dict, session: dict):
        my_cell = str(session.get("localPlayerCellId"))
        me = next((p for p in session.get("myTeam", [])
                   if str(p.get("cellId", "")) == my_cell), {})
        current = int(me.get("championId", 0) or 0)
        bench   = self._aram_bench_ids(session)
        prio    = [int(c) for c in cfg.get("roleChampions", {})
                   .get(ARAM_ROLE, {}).get("picks", [])]
        now     = time.monotonic()
        nm      = (lambda c: self._dd.name(c)) if self._dd else (lambda c: f"#{c}")

        # Track the champion in hand: for the import settle timer, and to tell
        # the user's own swap from one of ours.
        if current != self._aram_champ:
            self._aram_champ, self._aram_champ_since = current, now
            if current:
                if self._aram_initial is None:
                    self._aram_initial = current
                elif now < self._aram_pending or current in self._aram_tool_targets:
                    self._aram_tool_targets.add(current)   # our swap/reroll landed
                    self._aram_pending = 0.0
                elif self._aram_user_choice != current:
                    self._aram_user_choice = current
                    self._log(f"You swapped to {nm(current)} — keeping it.")

        _key = f"aram|{current}|{bench}|{session.get('rerollsRemaining')}"
        if _key != getattr(self, "_last_state_key", None):
            self._log(f"[tick] ARAM champ={current} bench={bench} "
                      f"rerolls={session.get('rerollsRemaining')} prio={prio}")
            self._last_state_key = _key

        user_locked = (self._aram_user_choice is not None
                       and current == self._aram_user_choice)
        if (prio and current and not user_locked
                and now - self._aram_last_act >= self.ARAM_ACT_GAP):
            target = (self._aram_swap_target(prio, current, bench)
                      if cfg.get("autoAramSwap") else None)
            if target:
                r = self._lcu.post(f"/lol-champ-select/v1/session/bench/swap/{target}")
                self._aram_last_act = now
                if r.status_code in (200, 204):
                    self._aram_tool_targets.add(target)
                    self._aram_pending = now + 4.0
                    self._log(f"ARAM: swapped {nm(current)} → {nm(target)} from the bench.")
                else:
                    self._log(f"[debug] ARAM swap HTTP {r.status_code} {r.text[:120]}")
            elif cfg.get("autoAramReroll") and self._aram_should_reroll(
                    prio, current, bench, session.get("rerollsRemaining", 0),
                    session.get("allowRerolling", True)):
                r = self._lcu.post("/lol-champ-select/v1/session/my-selection/reroll")
                self._aram_last_act = now
                if r.status_code in (200, 204):
                    self._aram_pending = now + 4.0   # whatever lands next is ours
                    self._log(f"ARAM: rerolled {nm(current)} — nothing on your "
                              f"list in hand or on the bench.")
                else:
                    self._log(f"[debug] ARAM reroll HTTP {r.status_code} {r.text[:120]}")

        # ── Imports once the champion in hand has settled ──
        if (current and self._dd_ready()
                and now - self._aram_champ_since >= self.ARAM_IMPORT_WAIT):
            key = (current, ARAM_ROLE)
            do_runes  = bool(cfg.get("autoRunes"))
            do_spells = bool(cfg.get("autoSpells"))
            if (do_runes or do_spells) and key != self._runes_key:
                self._runes_key = key
                threading.Thread(
                    target=self._import_runes_spells,
                    args=(current, ARAM_ROLE, do_runes, do_spells),
                    daemon=True,
                ).start()
            if cfg.get("autoItems") and key != self._items_key:
                self._items_key = key
                threading.Thread(
                    target=self._import_item_set,
                    args=(current, ARAM_ROLE),
                    daemon=True,
                ).start()

    def _role_for_unassigned(self, champ_id: int) -> str:
        """Blind pick and custom games assign no position, but op.gg runes and
        items need one. Use the role whose pick list has this champion highest,
        else the role op.gg says it's played in most this patch, else mid.
        Remembered per champion, so runes and items agree and it logs once."""
        cache = self.__dict__.setdefault("_unassigned_roles", {})
        lock = self.__dict__.setdefault("_unassigned_lock", threading.Lock())
        with lock:
            if champ_id in cache:
                return cache[champ_id]
            label = self._dd.name(champ_id) if self._dd else f"#{champ_id}"
            role = _role_from_lists(champ_id, (self._cfg() or {}).get("roleChampions"))
            why = f"{label} is on your {ROLE_LABEL.get(role, role)} list"
            if not role:
                meta = getattr(self, "_lane_meta", None)
                if not meta or time.time() - getattr(self, "_lane_meta_at", 0) > 6 * 3600:
                    try:
                        rec = _parse_opgg_record(_opgg_post({
                            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "lol_list_lane_meta_champions", "arguments": {
                                "position": "all", "desired_output_fields": [
                                    f"data.positions.{p}[].{{champion,role_rate}}"
                                    for p in DRAFT_POSITIONS]}}}, 15))
                        meta = _draft_parse_meta(rec, self._dd)
                        if any(meta.values()):
                            self._lane_meta, self._lane_meta_at = meta, time.time()
                    except Exception as e:
                        _dbg(f"[role] lane meta: {e}")
                role = _role_from_meta(champ_id, meta)
                why = f"op.gg's most-played role for {label}"
            if not role:
                role, why = "middle", "no role data for it"
            self._log(f"No assigned role (blind pick / custom game) — importing for "
                      f"{ROLE_LABEL.get(role, role)}: {why}.")
            cache[champ_id] = role
            return role

    def _import_runes_spells(self, champ_id: int, position: str,
                             do_runes: bool = True, do_spells: bool = True):
        """Import the meta rune page and/or summoner spells for the locked-in
        champion — runes and spells are toggled independently on the dashboard.
        Primary source: op.gg Diamond+ stats for this exact champion and role
        (the most-played page across recent diamond+ games). Falls back to the
        League client's own recommendation if op.gg is unavailable. Worker thread."""
        if not (do_runes or do_spells):
            return
        try:
            if not (position or "").strip():
                position = self._role_for_unassigned(champ_id)
            champ_name = self._dd.opgg_name(champ_id) if self._dd else None
            aram       = (position or "").lower() == ARAM_ROLE
            mode       = "aram" if aram else "ranked"
            # op.gg requires a position even for ARAM and then ignores it.
            opgg_pos   = "mid" if aram else OPGG_POSITION.get((position or "").lower())
            pos_label  = "ARAM" if aram else opgg_pos
            label      = self._dd.name(champ_id) if self._dd else f"#{champ_id}"

            prim = sub = None
            perks: list = []
            spells: list = []

            # ── Primary: op.gg Diamond+ for this champion + role ──
            if champ_name and opgg_pos:
                data = self._opgg_runes(champ_name, opgg_pos, mode)
                if data:
                    prim, perks, sub, spells = data
                    self._log(f"Runes: using Diamond+ meta for {label} ({pos_label}).")

            # ── Fallback: League client's own recommended page ──
            if not (prim and sub and perks):
                page = None
                for _ in range(5):
                    r = self._lcu.get("/lol-perks/v1/recommended-pages")
                    if r.status_code == 200:
                        cand = [p for p in r.json()
                                if int(p.get("championId", 0) or 0) == champ_id]
                        if cand:
                            pos = (position or "").upper()
                            page = next(
                                (p for p in cand
                                 if (p.get("position", "") or "").upper() == pos),
                                cand[0],
                            )
                            break
                    time.sleep(1)
                if page:
                    perks  = page.get("perks") or []
                    prim   = page.get("primaryPerkStyleId")
                    sub    = page.get("secondaryPerkStyleId")
                    if not spells:
                        spells = page.get("summonerSpellIds") or []

            # ── Apply runes ──
            if do_runes:
                if prim and sub and len(perks) >= 6:
                    rp = self._write_rune_page(f"Auto: {label}", prim, sub, perks)
                    if rp.status_code in (200, 201, 204):
                        self._log(f"Imported meta runes for {label}.")
                    else:
                        self._log(f"[runes] page create HTTP {rp.status_code} {rp.text[:120]}")
                else:
                    self._log(f"Runes: no meta data available for {label}.")

            # ── Apply summoner spells (meta if found, else role default) ──
            if do_spells:
                if len(spells) < 2:
                    spells = list(ROLE_SPELLS.get((position or "").lower(), (4, 14)))
                spells = _order_spells(spells, self._cfg())   # user's D / F keys
                rs = self._lcu.patch(
                    "/lol-champ-select/v1/session/my-selection",
                    {"spell1Id": int(spells[0]), "spell2Id": int(spells[1])},
                )
                if rs.status_code in (200, 204):
                    self._log(f"Imported meta summoner spells: D {_spell_name(spells[0])}"
                              f" · F {_spell_name(spells[1])}.")
                else:
                    self._log(f"[runes] spells HTTP {rs.status_code} {rs.text[:120]}")
        except Exception as e:
            self._log(f"[runes] error: {e}")

    def _opgg_runes(self, champ_name: str, opgg_pos: str, mode: str = "ranked"):
        """Query op.gg for the most-played Diamond+ rune page + spells for this
        champion and role (or ARAM, mode="aram"). Returns (primary_style,
        perk_ids, sub_style, spell_ids) or None. perk_ids = keystone+primary
        minors + secondary minors + shards."""
        try:
            body = {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": "lol_get_champion_analysis",
                    "arguments": {
                        "champion":  champ_name,
                        "position":  opgg_pos,
                        "tier":      "diamond_plus",
                        "game_mode": mode,
                        "desired_output_fields": [
                            "data.runes.primary_page_id",
                            "data.runes.primary_rune_ids",
                            "data.runes.secondary_page_id",
                            "data.runes.secondary_rune_ids",
                            "data.runes.stat_mod_ids",
                            "data.summoner_spells.ids",
                        ],
                    },
                },
            }
            text = _opgg_post(
                body, 15, on_retry=lambda e: self._log(_opgg_retry_msg(e)))

            m = _re.search(
                r"Runes\((\d+),\[([\d,]+)\],(\d+),\[([\d,]+)\],\[([\d,]+)\]",
                text,
            )
            if not m:
                return None
            prim   = int(m.group(1))
            sub    = int(m.group(3))
            primary_runes   = [int(x) for x in m.group(2).split(",") if x]
            secondary_runes = [int(x) for x in m.group(4).split(",") if x]
            shards          = [int(x) for x in m.group(5).split(",") if x]
            perks  = primary_runes + secondary_runes + shards

            spells: list = []
            sm = _re.search(r"SummonerSpells\(\[([\d,]+)\]", text)
            if sm:
                spells = [int(x) for x in sm.group(1).split(",") if x][:2]

            if prim and sub and len(perks) >= 6:
                return prim, perks, sub, spells
            return None
        except Exception as e:
            self._log(f"[runes] op.gg fetch failed: {e}")
            return None

    def _write_rune_page(self, name, prim, sub, perks, ours=("Auto:",)):
        """Put a rune page in the client and make it current. Overwrites a page
        the tool made before (name starts with one of `ours`) in place, so no
        free slot is needed; otherwise creates one, freeing a slot first. If
        the client still answers "max pages reached" (the slot count it
        reports can be wrong — 2026-12-22, laptop), frees one and retries
        once. Returns the last response."""
        body = {"name": name, "primaryStyleId": int(prim), "subStyleId": int(sub),
                "selectedPerkIds": [int(x) for x in perks], "current": True}
        try:
            pages = self._lcu.get("/lol-perks/v1/pages").json()
        except Exception:
            pages = []
        pages = pages if isinstance(pages, list) else []
        mine = [x for x in pages if str(x.get("name", "")).startswith(tuple(ours))
                and (x.get("isEditable") or x.get("isDeletable"))]
        for extra in mine[1:]:              # keep a single page of ours
            self._lcu.delete(f"/lol-perks/v1/pages/{extra.get('id')}")
        if mine:
            pid = mine[0].get("id")
            r = self._lcu.put(f"/lol-perks/v1/pages/{pid}", dict(body, id=pid))
            if r.status_code in (200, 201, 204):
                self._lcu.put("/lol-perks/v1/currentpage", pid)
                return r
            _dbg(f"[runes] overwrite page {pid}: HTTP {r.status_code} {r.text[:120]}")
            self._lcu.delete(f"/lol-perks/v1/pages/{pid}")
        self._make_rune_room()
        r = self._lcu.post("/lol-perks/v1/pages", body)
        if r.status_code == 400 and "max pages" in (r.text or "").lower():
            if self._make_rune_room(force=True):
                r = self._lcu.post("/lol-perks/v1/pages", body)
        return r

    def _make_rune_room(self, force=False):
        """Delete an editable rune page if we're at the page limit, so a new
        one can be created (`force`: the client said it's full, whatever the
        counts say). Prefers a page the tool made, then the least recently
        changed one. Returns True if a page was deleted."""
        try:
            pages = self._lcu.get("/lol-perks/v1/pages").json()
            editable = [p for p in pages if p.get("isDeletable")
                        or (p.get("isEditable") and p.get("isDeletable") is None)]
            if not force:
                inv   = self._lcu.get("/lol-perks/v1/inventory").json()
                limit = int(inv.get("ownedPageCount", 2) or 2)
                # The limit counts your own pages; the list also holds the
                # client's built-in (not editable) ones.
                if len(editable) < limit:
                    return False
            if not editable:
                return False
            target = next(
                (p for p in editable
                 if str(p.get("name", "")).startswith(("Auto:", "op.gg:"))),
                min(editable, key=lambda p: p.get("lastModifiedTime") or 0),
            )
            r = self._lcu.delete(f"/lol-perks/v1/pages/{target.get('id')}")
            if r.status_code in (200, 204):
                self._log(f"Rune pages full — replaced your page "
                          f"\"{target.get('name', '')}\".")
                return True
            _dbg(f"[runes] delete page: HTTP {r.status_code} {r.text[:120]}")
        except Exception as e:
            _dbg(f"[runes] make room: {e}")
        return False

    def _opgg_items(self, champ_name: str, opgg_pos: str, mode: str = "ranked"):
        """op.gg Diamond+ item IDs for a champion + role (or ARAM, mode="aram").
        Returns a dict with {starter, core, boots, situational} id lists, or None."""
        try:
            body = {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": "lol_get_champion_analysis",
                    "arguments": {
                        "champion": champ_name, "position": opgg_pos,
                        "tier": "diamond_plus", "game_mode": mode,
                        "desired_output_fields": [
                            "data.starter_items.ids", "data.core_items.ids",
                            "data.boots.ids", "data.fourth_items[].ids",
                            "data.fifth_items[].ids", "data.sixth_items[].ids",
                        ],
                    },
                },
            }
            rec = _parse_opgg_record(_opgg_post(
                body, 15, on_retry=lambda e: self._log(_opgg_retry_msg(e))))
        except Exception as e:
            self._log(f"[items] op.gg fetch failed: {e}")
            return None
        if not rec or "data" not in rec:
            return None
        d = rec["data"]

        def ids(x):
            return [int(i) for i in (x.get("ids") or [])] if isinstance(x, dict) else []

        # Situational: the top option from each of the 4th/5th/6th item slots.
        situational: list = []
        for k in ("fourth_items", "fifth_items", "sixth_items"):
            arr = d.get(k)
            if isinstance(arr, list):
                for opt in arr[:2]:
                    situational += ids(opt)
        # dedupe situational, keep order
        seen, situ = set(), []
        for i in situational:
            if i not in seen:
                seen.add(i); situ.append(i)

        out = {"starter": ids(d.get("starter_items")), "core": ids(d.get("core_items")),
               "boots": ids(d.get("boots")), "situational": situ}
        return out if out["core"] else None

    def _import_item_set(self, champ_id: int, position: str):
        """Build and push an op.gg Diamond+ item set for the locked-in champion
        to the League client. Worker thread. Replaces our own prior set."""
        try:
            if not (position or "").strip():
                position = self._role_for_unassigned(champ_id)
            champ_name = self._dd.opgg_name(champ_id) if self._dd else None
            aram       = (position or "").lower() == ARAM_ROLE
            mode       = "aram" if aram else "ranked"
            opgg_pos   = "mid" if aram else OPGG_POSITION.get((position or "").lower())
            pos_label  = "ARAM" if aram else opgg_pos
            label      = self._dd.name(champ_id) if self._dd else f"#{champ_id}"
            if not (champ_name and opgg_pos):
                return
            items = self._opgg_items(champ_name, opgg_pos, mode)
            if not items:
                self._log(f"Items: no Diamond+ item data for {label}.")
                return

            sid = self._get_summoner_id()
            if not sid:
                _dbg("[items] no summoner id"); return
            r = self._lcu.get(f"/lol-item-sets/v1/item-sets/{sid}/sets")
            if r.status_code != 200:
                self._log(f"[items] GET sets HTTP {r.status_code}")
                return
            data = r.json()
            # Drop any item set we created before so they don't pile up.
            existing = [s for s in (data.get("itemSets") or [])
                        if not str(s.get("title", "")).startswith("op.gg:")]

            def block(name, id_list):
                order, counts = [], {}
                for i in id_list:
                    i = int(i)
                    if i not in counts:
                        order.append(i); counts[i] = 0
                    counts[i] += 1
                if not order:
                    return None
                return {"type": name,
                        "items": [{"id": str(i), "count": counts[i]} for i in order]}

            blocks = [b for b in (
                block("Starting",    items["starter"]),
                block("Core",        items["core"]),
                block("Boots",       items["boots"]),
                block("Situational", items["situational"]),
            ) if b]
            if not blocks:
                return

            new_set = {
                "title": f"op.gg: {label} ({pos_label})",
                "type": "custom", "map": "any", "mode": "any",
                # first in the list (below) is what the client numbers first;
                # priority / top sortrank too, for clients that honor them
                "priority": True, "sortrank": 999999, "startedFrom": "blank",
                "associatedChampions": [int(champ_id)],
                "associatedMaps": [12] if aram else [11, 12],
                "uid": str(_uuid.uuid4()),
                "blocks": blocks,
            }
            data["itemSets"] = [new_set] + existing
            pr = self._lcu.put(f"/lol-item-sets/v1/item-sets/{sid}/sets", data)
            if pr.status_code in (200, 201, 204):
                self._log(f"Imported item set for {label} ({pos_label}).")
            else:
                self._log(f"[items] PUT sets HTTP {pr.status_code} {pr.text[:150]}")
                _dbg(f"[items] PUT failed HTTP {pr.status_code} {pr.text[:300]}")
        except Exception as e:
            self._log(f"[items] error: {e}")
            _dbg(f"[items] exception: {e}")

    # ── Party ready check ─────────────────────────────────────────────────────
    # Separate copies of the tool coordinate through a relay server the user runs
    # (config "relayUrl"). Each member POSTs its own (hashed) ready state; every
    # tool reads the party's ready set and the leader's tool starts the queue when
    # everyone is ready. The relay only ever sees opaque hashes — no names or IDs.
    @staticmethod
    def _h(prefix: str, *parts) -> str:
        raw = prefix + ":" + ":".join(str(p) for p in parts)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def _lobby_identity(self):
        """Return (group, my_key, members, is_leader, party, can_start) for the
        current lobby, or None if not in a lobby."""
        lob_r = self._lcu.get("/lol-lobby/v2/lobby")
        if lob_r.status_code != 200:
            return None
        lob = lob_r.json()
        members = lob.get("members", [])
        if not members:
            return None
        local = lob.get("localMember", {})
        my_sid = local.get("summonerId") or self._get_summoner_id()
        # Group key: prefer partyId; fall back to the sorted roster (same for all
        # members) so the relay groups the party consistently.
        party = lob.get("partyId") or "+".join(
            sorted(str(m.get("summonerId")) for m in members))
        group     = self._h("g", party)
        my_key    = self._h("m", party, my_sid)
        is_leader = bool(local.get("isLeader"))
        can_start = bool(lob.get("canStartActivity", True))
        return group, my_key, members, is_leader, party, can_start

    def _post_ready(self, url: str, group: str, my_key: str, ready: bool) -> bool:
        try:
            r = requests.post(
                f"{url}/ready",
                json={"party": group, "member": my_key, "ready": bool(ready)},
                timeout=6,
            )
            return r.status_code == 200
        except Exception as e:
            self._log(f"Ready: can't reach relay at {url} ({e})")
            return False

    def broadcast_party_ready(self, ready: bool, log_all: bool = False) -> bool:
        """POST our ready/unready state to the relay. Called by the UI."""
        url = (self._cfg().get("relayUrl") or "").strip().rstrip("/")
        if not url:
            self._log("Ready: no relay URL set — add it in Settings.")
            return False
        ident = self._lobby_identity()
        if not ident:
            return False
        group, my_key = ident[0], ident[1]
        if self._post_ready(url, group, my_key, ready):
            self._i_am_ready = bool(ready)   # remembered for the heartbeat
            return True
        return False

    def _relay_party_state(self, url: str, group: str):
        """Return (present_set, ready_set) from the relay. present_set is None if
        the relay is an older version that doesn't report presence."""
        try:
            r = requests.get(f"{url}/party", params={"id": group}, timeout=6)
            if r.status_code == 200:
                data = r.json()
                ready   = set(data.get("ready", []))
                present = set(data["present"]) if "present" in data else None
                return present, ready
        except Exception:
            pass
        return None, set()

    def _handle_party_ready(self):
        cfg = self._cfg()
        try:
            now       = time.monotonic()
            size_due  = now - getattr(self, "_last_size_poll",  0) >= 1.0
            relay_due = now - getattr(self, "_last_relay_poll", 0) >= 2.0

            ready_up = cfg.get("readyUpEnabled", True)
            url      = (cfg.get("relayUrl") or "").strip().rstrip("/")
            # Relay poll only makes sense when the feature is on and a URL exists.
            do_relay = relay_due and ready_up and bool(url)

            if not size_due and not do_relay:
                return

            # One _lobby_identity() call shared by both polls.
            ident = self._lobby_identity()

            if size_due:
                self._last_size_poll = now
                if ident:
                    self._party_size       = len(ident[2])
                    self._size_none_streak = 0
                else:
                    self._size_none_streak = getattr(self, "_size_none_streak", 0) + 1
                    if self._size_none_streak >= 3:
                        self._party_size = 0
                _dbg(f"size_poll: party_size={self._party_size} none_streak={getattr(self,'_size_none_streak',0)}" +
                     (f" members={len(ident[2])}" if ident else " (None)"))

            if not do_relay:
                return
            self._last_relay_poll = now

            if not ident:
                self._ready_count   = 0
                self._present_count = 0
                _dbg("relay_poll: no ident → pc=0 rc=0")
                return
            group, my_key, members, is_leader, party, can_start = ident

            # Heartbeat presence every cycle so the relay knows this member has
            # the tool running (independent of ready state). Members without the
            # tool never appear, so they're excluded from the ready check.
            self._post_ready(url, group, my_key, self._i_am_ready)

            present_set, ready_set = self._relay_party_state(url, group)
            member_keys = {self._h("m", party, m.get("summonerId")) for m in members}
            if present_set is None:        # old relay — fall back to whole roster
                present_set = member_keys
            present_count = len(present_set & member_keys)
            ready_count   = len(ready_set & member_keys)
            _dbg(f"relay_poll: members={len(members)} present_set={len(present_set)} "
                 f"member_keys={len(member_keys)} pc={present_count} rc={ready_count}")

            self._ready_count   = ready_count
            self._present_count = present_count

            # Sound: remind ME to ready up once all OTHER tool users are ready —
            # but never once I've readied up myself, even if that happens while
            # the 30s reminder delay is still counting down.
            others_present   = present_count - 1
            others_ready_cnt = ready_count - (1 if self._i_am_ready else 0)
            all_others_ready = others_present > 0 and others_ready_cnt == others_present
            should_remind    = all_others_ready and not self._i_am_ready
            if should_remind and not self._others_ready_notified:
                self._others_ready_notified = True
                if cfg.get("neekoSoundEnabled", True):
                    vol = max(0, min(100, int(cfg.get("neekoSoundVolume", 80)))) / 100.0
                    self._sound_cancel.clear()
                    _delayed_play(READY_SOUND, self._sound_cancel, delay=30.0, volume=vol)
            elif not should_remind:
                self._others_ready_notified = False
                self._sound_cancel.set()

            # If the user drops to being the only tool user (or solo), clear
            # their ready state so it doesn't silently persist into the next
            # party (where the button won't be visible to let them undo it).
            if present_count <= 1 and self._i_am_ready:
                self._i_am_ready  = False
                self._ready_count = 0
                ready_count       = 0

            status = f"{ready_count}/{present_count}"
            if status != self._last_ready_status:
                extra = ("" if present_count == len(members)
                         else f"  ({len(members)} in party)")
                self._log(f"Party ready: {ready_count}/{present_count} tool users ready.{extra}")
                self._last_ready_status = status

            if not is_leader:
                return
            # Start once everyone who HAS the tool is ready (members without it
            # are ignored). present_count >= 1 always includes us (the leader).
            all_ready = (present_count >= 1 and ready_count == present_count)
            if all_ready and not self._queue_started and can_start:
                r = self._lcu.post("/lol-lobby/v2/lobby/matchmaking/search")
                if r.status_code in (200, 204):
                    self._queue_started = True
                    self._log("Everyone is ready — starting queue!")
                else:
                    self._log(f"[party] start queue HTTP {r.status_code} {r.text[:120]}")
            elif not all_ready and self._queue_started:
                # Someone switched to unready after the queue started — cancel it.
                r = self._lcu.delete("/lol-lobby/v2/lobby/matchmaking/search")
                if r.status_code in (200, 204):
                    self._queue_started = False
                    self._log("Someone unreadied — queue canceled.")
                else:
                    self._log(f"[party] cancel queue HTTP {r.status_code} {r.text[:120]}")
        except Exception as exc:
            self._log(f"[party] error: {exc}")

    def _commit_action(self, action: dict, champ: int, complete: bool) -> bool:
        """PATCH an action with the full reference body. complete=True locks the
        pick/ban; complete=False only hovers (pre-pick intent)."""
        aid = int(action.get("id", -1))
        body = {
            "actorCellId":  action.get("actorCellId"),
            "championId":   champ,
            "completed":    complete,
            "id":           aid,
            "isAllyAction": True,
            "type":         action.get("type", "string"),
        }
        r = self._lcu.patch(f"/lol-champ-select/v1/session/actions/{aid}", body)
        _dbg(f"[commit] type={action.get('type')} aid={aid} champ={champ} "
             f"complete={complete} -> HTTP {r.status_code}"
             + ("" if r.status_code in (200, 204) else f" body={r.text[:300]}"))
        if r.status_code not in (200, 204):
            self._log(f"[{action.get('type')}] PATCH HTTP {r.status_code} body={r.text[:150]}")
            return False
        return True

    # ── LCU helpers ───────────────────────────────────────────────────────────
    def _get_summoner_id(self) -> int:
        try:
            return int(
                self._lcu.get(
                    "/lol-summoner/v1/current-summoner"
                ).json()["summonerId"]
            )
        except Exception:
            return 0

    def _get_pickable_ids(self) -> set:
        # Use the session-scoped endpoint so Practice Tool (all champs available)
        # and normal games (ownership/free-rotation filtered) both work correctly.
        try:
            r = self._lcu.get("/lol-champ-select/v1/pickable-champion-ids")
            if r.status_code == 200:
                data = r.json()
                if data:
                    return {int(c) for c in data}
        except Exception:
            pass
        # Fallback: assume everything is pickable
        return set(range(1_000_000))

    @property
    def is_aram(self) -> bool:
        """ARAM or an ARAM variant (ARAM: Mayhem = "KIWI", any map-12 queue)."""
        return _is_aram(self.game_mode, self.map_id)

    def _dd_ready(self) -> bool:
        """True once champion names are loaded (or no DDragon is attached).
        Imports wait for it — run with bare ids they look up nothing and,
        because each import fires once per champion, never run again."""
        return self._dd is None or bool(self._dd.all_ids())

    @staticmethod
    def _best(priority: list, unavailable: set, playable: set):
        """Return highest-priority champion that is playable and not unavailable."""
        for cid in priority:
            if cid not in unavailable and cid in playable:
                return cid
        return None

    def _get_friends(self) -> set:
        """Return the set of friend summoner IDs, cached for 30 seconds."""
        if time.monotonic() - self._friends_ts < 30:
            return self._friends_cache
        try:
            r = self._lcu.get("/lol-chat/v1/friends")
            if r.status_code == 200:
                self._friends_cache = {
                    int(f["summonerId"])
                    for f in r.json()
                    if f.get("summonerId")
                }
                self._friends_ts = time.monotonic()
        except Exception:
            pass
        return self._friends_cache

    def _send_party_chat(self, message: str, delay: float = 2.5):
        """Post a message to the party lobby chat. Waits `delay` seconds first so
        the lobby has time to initialise after an invite accept. Retries up to 4×."""
        def _do():
            time.sleep(delay)
            for attempt in range(5):
                try:
                    r = self._lcu.get("/lol-chat/v1/conversations")
                    _dbg(f"party_chat attempt={attempt} status={r.status_code}")
                    if r.status_code != 200:
                        self._log(f"[chat] conversations {r.status_code} (attempt {attempt})")
                        time.sleep(1.0)
                        continue
                    convs = r.json()
                    types = [c.get("type") for c in convs]
                    _dbg(f"party_chat: {len(convs)} convs types={types}")
                    party_conv = next(
                        (c for c in convs
                         if c.get("type") in ("party", "customGame")), None)
                    if not party_conv:
                        self._log(f"[chat] no party conv yet (types={types}, attempt {attempt})")
                        time.sleep(1.0)
                        continue
                    cid = party_conv.get("id", "")
                    if not cid:
                        self._log("[chat] party conv has no id")
                        return
                    r2 = self._lcu.post(
                        f"/lol-chat/v1/conversations/{cid}/messages",
                        {"body": message, "type": "chat"},
                    )
                    _dbg(f"party_chat: post status={r2.status_code}")
                    if r2.status_code in (200, 204):
                        return   # success
                    self._log(f"[chat] post failed {r2.status_code}")
                    return
                except Exception as exc:
                    _dbg(f"party_chat: exception {exc}")
                    self._log(f"[chat] exception: {exc}")
                    return
        threading.Thread(target=_do, daemon=True).start()

    def _handle_invites(self, cfg: dict):
        """Accept pending lobby invites from friends (optionally whitelist-filtered)."""
        if not cfg.get("autoAcceptInvites"):
            return
        try:
            r = self._lcu.get("/lol-lobby/v2/received-invitations")
            _dbg(f"[invite] received-invitations status={r.status_code}")
            if r.status_code != 200:
                return
            all_invs = r.json()
            _dbg(f"[invite] raw invites: {all_invs}")
            pending = [
                inv for inv in all_invs
                if inv.get("state") == "Pending"
                and inv.get("invitationId") not in self._accepted_invites
            ]
            _dbg(f"[invite] pending count={len(pending)}")
        except Exception as exc:
            _dbg(f"[invite] exception fetching invites: {exc}")
            return
        if not pending:
            return

        friends   = self._get_friends()
        _dbg(f"[invite] friends count={len(friends)} ids={list(friends)[:10]}")
        whitelist = {n.strip().lower()
                     for n in cfg.get("inviteWhitelist", []) if n.strip()}

        for inv in pending:
            inv_id      = inv.get("invitationId", "")
            sender_id   = int(inv.get("fromSummonerId", 0) or 0)
            sender_name = inv.get("fromSummonerName", str(sender_id))
            _dbg(f"[invite] checking inv={inv_id} sender_id={sender_id} sender_name={sender_name!r}")

            if sender_id not in friends:
                _dbg(f"[invite] sender_id={sender_id} not in friends — skipping")
                continue
            if whitelist and sender_name.lower() not in whitelist:
                _dbg(f"[invite] {sender_name!r} not in whitelist {whitelist} — skipping")
                continue

            first_seen = self._invite_seen.get(inv_id)
            if first_seen is None:
                self._invite_seen[inv_id] = time.monotonic()
                _dbg(f"[invite] first_seen — waiting one tick")
                continue
            if time.monotonic() - first_seen < 0.5:
                continue

            r2 = self._lcu.post(
                f"/lol-lobby/v2/received-invitations/{inv_id}/accept")
            _dbg(f"[invite] accept status={r2.status_code} body={r2.text[:200]}")
            if r2.status_code in (200, 204):
                self._log(f"Auto-accepted invite from {sender_name}")
                self._accepted_invites.add(inv_id)
                self._invite_seen.pop(inv_id, None)
                self._send_party_chat("Party invite auto-accepted")
            else:
                self._log(f"[invite] Accept failed for {sender_name}: HTTP {r2.status_code}")


# ── Theme colors  (League of Legends "hextech" palette) ────────────────────────
DARK   = "#0a141f"   # main content background (deep navy)
DARKER = "#050a12"   # sidebar / header background
PANEL  = "#0f1c2b"   # inputs, listboxes, secondary buttons
GOLD   = "#c8aa6e"   # hextech gold accent
GREEN  = "#0fb894"   # on / connected (hextech teal-green)
RED    = "#c0392b"   # off / errors
TEXT   = "#cdd6e0"   # primary text
WHITE  = "#f0e6d2"   # LoL parchment off-white

# Redesign palette
SIDEBAR     = DARKER
HEADER      = DARKER
CARD        = "#0d1a28"   # card / tile surface
CARD_BORDER = "#785a28"   # hextech gold hairline outline
EDGE_GOLD   = "#5c4a24"   # dim gold edge / rules
BRIGHT_GOLD = "#f0d5a0"   # highlight ticks
TRACK_OFF   = "#32414f"   # toggle track when off
TEXT_BRIGHT = "#f0e6d2"   # card titles, stat values (parchment)
MUTED       = "#7a8ba0"   # subtitles (muted blue-grey)
FAINT       = "#586a7c"   # hints / stat labels
NAV_ACTIVE  = "#0f2133"   # highlighted sidebar row
TEAL        = "#0ac8b9"   # hextech teal highlight
SCOUT_BAD   = "#f1786c"   # scouting: weak spots / bad numbers (readable on navy)
SCOUT_GOOD  = "#2bd1a4"   # scouting: strengths / good numbers
SCOUT_NOTE  = "#a7b6c6"   # scouting: neutral notes
FIELD_BG    = "#050a12"   # recessed input fields (clearly visible on cards)
BTN_BG      = "#1e3350"   # secondary buttons (visible on DARK and CARD)
BTN_HOV     = "#2a456a"   # secondary button hover
CHIP_BG     = "#16283f"   # squishy champion tag fill
CHIP_BADGE  = "#0e1c2e"   # rank-number badge fill inside a chip

# Virtual-key codes for F-keys and navigation keys (overlay hotkey system)
_OVERLAY_VK = {
    "F1":  0x70, "F2":  0x71, "F3":  0x72, "F4":  0x73,
    "F5":  0x74, "F6":  0x75, "F7":  0x76, "F8":  0x77,
    "F9":  0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
    "Home": 0x24, "End": 0x23, "Insert": 0x2D, "Delete": 0x2E,
    "Prior": 0x21, "Next": 0x22,   # PgUp / PgDn (tkinter keysym names)
    "Tab": 0x09,                   # League's scoreboard key
}
_OVERLAY_MOD_VK      = {"Ctrl": 0x11, "Shift": 0x10, "Alt": 0x12}
_OVERLAY_KEY_DISPLAY = {"Prior": "PgUp", "Next": "PgDn"}
# Tkinter keysyms that are pure modifier keys — skip these during capture.
_OVERLAY_IGNORE_KEYS = {
    "Control_L", "Control_R", "Shift_L", "Shift_R",
    "Alt_L", "Alt_R", "Meta_L", "Meta_R",
    "Super_L", "Super_R", "Caps_Lock", "Num_Lock", "Scroll_Lock",
}

def _overlay_key_vk(key: str) -> int:
    """Resolve a bare key name to a Windows VK code (0 if unknown)."""
    vk = _OVERLAY_VK.get(key)
    if vk:
        return vk
    if len(key) == 1:
        k = key.upper()
        if "A" <= k <= "Z":
            return ord(k)          # 0x41–0x5A
        if "0" <= k <= "9":
            return ord(k)          # 0x30–0x39
    return 0

def _overlay_parse_combo(combo: str):
    """'Ctrl+K' → ([mod_vk, …], key_vk). Returns ([], 0) if unresolvable."""
    parts = combo.strip().split("+")
    key   = parts[-1]
    mods  = [_OVERLAY_MOD_VK[p] for p in parts[:-1] if p in _OVERLAY_MOD_VK]
    return (mods, _overlay_key_vk(key))

def _overlay_combo_label(combo: str) -> str:
    """Human-readable form of a stored combo string, e.g. 'Ctrl+Prior' → 'Ctrl+PgUp'."""
    if not combo:
        return "None"
    parts = combo.split("+")
    parts[-1] = _OVERLAY_KEY_DISPLAY.get(parts[-1], parts[-1])
    return "+".join(parts)

# ── Typography  (one source of truth for every widget) ─────────────────────────
FONT_SECTION = ("Segoe UI", 12, "bold")   # ornamented section headers
FONT_TITLE   = ("Segoe UI", 13)           # card / automation titles
FONT_LABEL   = ("Segoe UI", 10)           # standard labels
FONT_SMALL   = ("Segoe UI", 9)            # secondary text / inputs
FONT_HINT    = ("Segoe UI", 8)            # sub-hints
FONT_BTN     = ("Segoe UI", 9, "bold")    # buttons
FONT_MONO    = ("Consolas", 10)           # log console
FONT_STATUS  = ("Segoe UI", 10)           # header status readouts (uniform)

# Shared surfaces
TIP_BG  = "#12263a"   # tooltip background (dark navy)

BTN_STYLE = dict(relief="flat", cursor="hand2", font=FONT_BTN,
                 activeforeground=WHITE)


def _shade(hex_color: str, factor: float) -> str:
    """Lighten (factor>1) or darken (factor<1) a #rrggbb colour."""
    try:
        r = int(hex_color[1:3], 16); g = int(hex_color[3:5], 16); b = int(hex_color[5:7], 16)
        r = max(0, min(255, int(r * factor)))
        g = max(0, min(255, int(g * factor)))
        b = max(0, min(255, int(b * factor)))
        return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return hex_color


def _blend(c1: str, c2: str, t: float) -> str:
    """Linearly interpolate between two #rrggbb colours (t: 0→c1, 1→c2)."""
    try:
        a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
        b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
        r = [int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3)]
        return f"#{r[0]:02x}{r[1]:02x}{r[2]:02x}"
    except Exception:
        return c2 if t >= 0.5 else c1


# Tk's Canvas has no anti-aliasing for arcs / ovals / diagonal lines — hand
# drawn rounded shapes look visibly jagged ("grainy") at widget size. These
# helpers render each shape once via PIL at 4x scale and downsample with
# LANCZOS (true anti-aliasing), caching by (size, colours) so repeated draws
# are free. The module-level caches also keep every PhotoImage referenced,
# which Tk requires — an un-referenced PhotoImage is silently garbage
# collected and vanishes from the canvas.
_SHAPE_CACHE = {}
_SS = 4   # supersampling factor

def _render_pill_image(w: int, h: int, fill: str, border: str, border_width=1.6):
    w = max(h, int(round(w)))
    key = ("pill", w, h, fill, border, round(border_width * 10))
    if key in _SHAPE_CACHE:
        return _SHAPE_CACHE[key]
    photo = None
    try:
        from PIL import Image, ImageDraw, ImageTk
        W, H = w * _SS, h * _SS
        im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d  = ImageDraw.Draw(im)
        r  = H // 2
        d.rounded_rectangle([0, 0, W - 1, H - 1], radius=r, fill=fill)
        bw = max(1, int(round(border_width * _SS)))
        if border != fill:
            d.rounded_rectangle([bw / 2, bw / 2, W - 1 - bw / 2, H - 1 - bw / 2],
                                radius=max(1, r - bw // 2), outline=border, width=bw)
        photo = ImageTk.PhotoImage(im.resize((w, h), Image.LANCZOS))
    except Exception:
        photo = None
    _SHAPE_CACHE[key] = photo
    return photo

def _render_circle_image(diameter: int, fill=None, outline=None, outline_width=1.6):
    """Anti-aliased circle: optional filled interior and/or outline ring
    (transparent elsewhere). Returns a PhotoImage, or None if PIL missing."""
    key = ("circle", diameter, fill, outline, round(outline_width * 10))
    if key in _SHAPE_CACHE:
        return _SHAPE_CACHE[key]
    photo = None
    try:
        from PIL import Image, ImageDraw, ImageTk
        D = diameter * _SS
        im = Image.new("RGBA", (D, D), (0, 0, 0, 0))
        d  = ImageDraw.Draw(im)
        inset = _SS  # keep the stroke off the very edge so it isn't clipped
        if fill is not None:
            d.ellipse([inset, inset, D - 1 - inset, D - 1 - inset], fill=fill)
        if outline is not None:
            bw = max(1, int(round(outline_width * _SS)))
            d.ellipse([inset, inset, D - 1 - inset, D - 1 - inset],
                      outline=outline, width=bw)
        photo = ImageTk.PhotoImage(im.resize((diameter, diameter), Image.LANCZOS))
    except Exception:
        photo = None
    _SHAPE_CACHE[key] = photo
    return photo

def _render_diamond_image(size: int, fill: str, outline: str, outline_width=1.4):
    """Anti-aliased diamond (rotated square) for slider handles / accents."""
    key = ("diamond", size, fill, outline, round(outline_width * 10))
    if key in _SHAPE_CACHE:
        return _SHAPE_CACHE[key]
    photo = None
    try:
        from PIL import Image, ImageDraw, ImageTk
        S = size * _SS
        im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        d  = ImageDraw.Draw(im)
        m  = _SS
        pts = [(S / 2, m), (S - m, S / 2), (S / 2, S - m), (m, S / 2)]
        d.polygon(pts, fill=fill, outline=outline,
                  width=max(1, int(round(outline_width * _SS))))
        photo = ImageTk.PhotoImage(im.resize((size, size), Image.LANCZOS))
    except Exception:
        photo = None
    _SHAPE_CACHE[key] = photo
    return photo


class HexCard(tk.Canvas):
    """A League-style angular panel: chamfered corners, a gold hairline border,
    and bright gold ticks on two opposite corners. Content goes in `.body`.

    autofit=True makes the card grow to fit its content's height (for panels
    with variable content, e.g. settings sections)."""

    def __init__(self, parent, fill=CARD, border=CARD_BORDER, chamfer=13,
                 width=300, height=96, bg=DARK, autofit=False):
        super().__init__(parent, width=width, height=height, bg=bg,
                         highlightthickness=0, bd=0)
        self._fill    = fill
        self._border  = border
        self._ch      = chamfer
        self._autofit = autofit
        self.body     = tk.Frame(self, bg=fill)
        self._win     = self.create_window(3, 3, window=self.body, anchor="nw")
        self.bind("<Configure>", self._redraw)
        if autofit:
            self.body.bind("<Configure>", self._on_body)

    def _on_body(self, _e):
        need = self.body.winfo_reqheight() + 6
        if need != int(self["height"]):
            self.config(height=need)

    def _redraw(self, e):
        self.delete("shape")
        w, h, c = e.width, e.height, self._ch
        pts = [c, 0, w - c, 0, w - 1, c, w - 1, h - c,
               w - c, h - 1, c, h - 1, 0, h - c, 0, c]
        self.create_polygon(pts, fill=self._fill, outline=self._border,
                            width=1, tags="shape")
        # Bright hextech ticks on the top-left and bottom-right chamfers.
        self.create_line(0, c, c, 0, fill=GOLD, width=2, tags="shape")
        self.create_line(w - c, h - 1, w - 1, h - c, fill=GOLD, width=2,
                         tags="shape")
        self.tag_lower("shape")
        # Keep the content frame inset just inside the border.
        self.coords(self._win, 3, 3)
        if self._autofit:
            self.itemconfig(self._win, width=w - 6)          # height = content
        else:
            self.itemconfig(self._win, width=w - 6, height=h - 6)


class HexButton(tk.Canvas):
    """A League-style angular action button with chamfered corners, a gold
    border and corner ticks. Reconfigure its look with set_look()."""

    def __init__(self, parent, command, width=230, height=46, chamfer=9, bg=DARK):
        super().__init__(parent, width=width, height=height, bg=bg,
                         highlightthickness=0, bd=0)
        self._command = command
        self._ch      = chamfer
        self._text    = "START"
        self._fill    = DARK
        self._border  = GOLD
        self._fg      = GOLD
        self._enabled = True
        self._hover   = False
        self.bind("<Button-1>", self._click)
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<Configure>", lambda _e: self._draw())
        self.config(cursor="hand2")

    def set_look(self, text, fill, border, fg, enabled):
        self._text, self._fill, self._border = text, fill, border
        self._fg, self._enabled = fg, enabled
        self.config(cursor="hand2" if enabled else "arrow")
        self._draw()

    def _click(self, _e):
        if self._enabled and self._command:
            self._command()

    def _enter(self, _e):
        self._hover = True;  self._draw()

    def _leave(self, _e):
        self._hover = False; self._draw()

    def _draw(self):
        self.delete("all")
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 1:
            w = int(self["width"])
        if h <= 1:
            h = int(self["height"])
        c = self._ch
        fill = self._fill
        if self._enabled and self._hover:
            fill = _shade(fill, 1.18)
        pts = [c, 0, w - c, 0, w - 1, c, w - 1, h - c,
               w - c, h - 1, c, h - 1, 0, h - c, 0, c]
        self.create_polygon(pts, fill=fill, outline=self._border, width=1)
        tick = DARK if fill.lower() == GOLD.lower() else GOLD
        self.create_line(0, c, c, 0, fill=tick, width=2)
        self.create_line(w - c, h - 1, w - 1, h - c, fill=tick, width=2)
        self.create_text(w / 2, h / 2, text=self._text, fill=self._fg,
                         font=("Segoe UI", 12, "bold"))


class HexSlider(tk.Canvas):
    """A horizontal slider with an always-visible gold diamond handle and a
    gold-filled track. Click or drag to set a value between minv and maxv
    (snapped to step); calls command(value)."""

    def __init__(self, parent, value=80, command=None, width=170, height=24,
                 bg=CARD, minv=0, maxv=100, step=1, enabled=True):
        super().__init__(parent, width=width, height=height, bg=bg,
                         highlightthickness=0, bd=0,
                         cursor="hand2" if enabled else "arrow")
        self._minv    = minv
        self._maxv    = maxv
        self._step    = step
        self._command = command
        self._pad     = 10
        self._enabled = enabled
        self._val     = self._snap(value)
        self.bind("<Button-1>", self._set_from_x)
        self.bind("<B1-Motion>", self._set_from_x)
        self.bind("<Configure>", lambda _e: self._draw())
        self._draw()

    def _snap(self, val):
        val = max(self._minv, min(self._maxv, val))
        val = round((val - self._minv) / self._step) * self._step + self._minv
        return int(val) if float(self._step).is_integer() else round(val, 2)

    def _pxw(self):
        w = self.winfo_width()
        return w if w > 1 else int(self["width"])

    def _draw(self):
        self.delete("all")
        w = self._pxw()
        h = int(self["height"])
        pad, cy = self._pad, h // 2
        x0, x1 = pad, w - pad
        frac = (self._val - self._minv) / (self._maxv - self._minv)
        hx = x0 + (x1 - x0) * frac
        groove_col  = EDGE_GOLD   if self._enabled else TRACK_OFF
        fill_col    = GOLD        if self._enabled else TRACK_OFF
        handle_fill = GOLD        if self._enabled else MUTED
        handle_edge = BRIGHT_GOLD if self._enabled else MUTED
        # groove, then filled portion up to the handle
        self.create_line(x0, cy, x1, cy, fill=groove_col, width=3,
                         capstyle="round")
        self.create_line(x0, cy, hx, cy, fill=fill_col, width=3, capstyle="round")
        # always-visible diamond handle (anti-aliased)
        hs  = 16
        him = _render_diamond_image(hs, handle_fill, handle_edge, outline_width=1.4)
        if him is not None:
            self._handle_img = him
            self.create_image(hx, cy, image=him)
        else:
            r = 7
            self.create_polygon(hx, cy - r, hx + r, cy, hx, cy + r, hx - r, cy,
                                fill=handle_fill, outline=handle_edge)

    def _set_from_x(self, e):
        if not self._enabled:
            return
        w = self._pxw()
        pad = self._pad
        frac = (e.x - pad) / max(1, (w - 2 * pad))
        val = self._minv + max(0.0, min(1.0, frac)) * (self._maxv - self._minv)
        self._val = self._snap(val)
        self._draw()
        if self._command:
            self._command(self._val)

    def set(self, val):
        self._val = self._snap(val)
        self._draw()

    def get(self):
        return self._val

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        self.config(cursor="hand2" if self._enabled else "arrow")
        self._draw()


class ToggleSwitch(tk.Canvas):
    """iOS-style pill toggle. Green track when on, grey when off.

    Clicking flips the state, redraws, and calls command(new_state).
    Use .set(value) to change state programmatically (silent by default)."""

    W, H = 48, 26

    def __init__(self, parent, initial=False, command=None, bg=CARD):
        super().__init__(parent, width=self.W, height=self.H, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self._on      = bool(initial)
        self._pos     = 1.0 if self._on else 0.0   # animation progress 0→1
        self._anim    = None
        self._command = command
        self.bind("<Button-1>", self._click)
        self._draw()

    def _draw(self):
        self.delete("all")
        p = self._pos
        # Track colour fades grey→green as the knob slides across.
        track = _blend(TRACK_OFF, GREEN, p)
        timg  = _render_pill_image(self.W - 4, self.H - 4, track, track)
        if timg is not None:
            self._track_img = timg
            self.create_image(2, 2, anchor="nw", image=timg)
        else:
            r = (self.H - 4) / 2
            self.create_oval(2, 2, 2 + 2 * r, self.H - 2, fill=track, outline=track)
            self.create_oval(self.W - 2 - 2 * r, 2, self.W - 2, self.H - 2,
                             fill=track, outline=track)
            self.create_rectangle(2 + r, 2, self.W - 2 - r, self.H - 2,
                                  fill=track, outline=track)
        d, pad = self.H - 8, 4                  # knob diameter, edge padding
        off_x  = pad
        on_x   = self.W - pad - d
        kx     = off_x + (on_x - off_x) * p     # interpolated knob position
        knob   = _blend("#c9cdd2", WHITE, p)
        kimg   = _render_circle_image(d, fill=knob)
        if kimg is not None:
            self._knob_img = kimg
            self.create_image(kx + d / 2, self.H / 2, image=kimg)
        else:
            self.create_oval(kx, pad, kx + d, pad + d, fill=knob, outline=knob)

    def _animate_to(self, target):
        """Step the knob toward target (0 or 1) a few frames for a slide."""
        if self._anim is not None:
            self.after_cancel(self._anim)
            self._anim = None

        def _step():
            diff = target - self._pos
            if abs(diff) <= 0.16:
                self._pos = target
                self._draw()
                self._anim = None
                return
            self._pos += 0.22 if diff > 0 else -0.22
            self._draw()
            self._anim = self.after(12, _step)

        _step()

    def _click(self, _evt):
        self._on = not self._on
        self._animate_to(1.0 if self._on else 0.0)
        if self._command:
            self._command(self._on)

    def set(self, value, silent=True):
        value = bool(value)
        if value == self._on:
            return
        self._on = value
        self._animate_to(1.0 if value else 0.0)
        if not silent and self._command:
            self._command(self._on)

    def get(self):
        return self._on


class ChampionChip(tk.Canvas):
    """A single squishy, pill-shaped champion tag: a circular portrait
    avatar (with a small rank badge tucked in its corner) + name + a small
    "×" remove hotspot. Purely a rendering widget — drag/remove interaction
    is owned and driven entirely by the parent ChampionList."""

    HEIGHT = 34
    _REMOVE_W = 26   # width of the clickable "×" hit zone, from the right edge

    def __init__(self, parent, key, label, accent, bg=CARD, icon=None, stats=None):
        super().__init__(parent, height=self.HEIGHT, bg=bg,
                         highlightthickness=0, bd=0, cursor="fleur")
        self.key           = key
        self._label        = label
        self._accent       = accent
        self._icon         = icon   # ImageTk.PhotoImage (circular) or None
        self._stats        = stats  # (games, wins) | "nodata" | None (not fetched)
        self._rank         = 0
        self._dragging     = False
        self._hover_remove = False
        self._ghost        = False
        self._cur_y        = 0.0    # animated Y position (owned by ChampionList)
        self._target_y     = 0.0
        self.bind("<Configure>", lambda _e: self._draw())
        self._draw()

    def set_rank(self, n: int):
        self._rank = n
        self._draw()

    def set_icon(self, icon):
        self._icon = icon
        self._draw()

    def set_dragging(self, on: bool):
        if on == self._dragging:
            return
        self._dragging = on
        self._draw()

    def set_hover_remove(self, on: bool):
        if on == self._hover_remove:
            return
        self._hover_remove = on
        self._draw()

    def set_ghost(self, on: bool):
        self._ghost = on
        self._draw()

    def hit_remove(self, x: int) -> bool:
        w = self.winfo_width() or 260
        return x >= w - self._REMOVE_W

    def _pxw(self):
        w = self.winfo_width()
        return w if w > 1 else 260

    def _pill(self, fill, border, width=1):
        """Draw the pill background+border. Prefers a PIL-supersampled,
        anti-aliased render (Tk's native arcs/lines have no anti-aliasing
        and look jagged/"grainy" at this size); falls back to hand-drawn
        vector shapes only if PIL is unavailable."""
        w_px, h = self._pxw(), self.HEIGHT
        img = _render_pill_image(w_px, h, fill, border, border_width=width)
        if img is not None:
            self._pill_img = img   # keep a reference — Tk GCs unreferenced PhotoImages
            self.create_image(0, 0, anchor="nw", image=img)
        else:
            self._pill_vector(fill, border, width=max(1, int(round(width))))

    def _pill_vector(self, fill, border, width=1):
        w, h = self._pxw(), self.HEIGHT
        r = h / 2
        self.create_arc(0, 0, h, h, start=90, extent=180, fill=fill, outline=fill)
        self.create_arc(w - h, 0, w, h, start=-90, extent=180, fill=fill, outline=fill)
        self.create_rectangle(r, 0, w - r, h, fill=fill, outline=fill)
        self.create_arc(1, 1, h - 1, h - 1, start=90, extent=180,
                        style="arc", outline=border, width=width)
        self.create_arc(w - h + 1, 1, w - 1, h - 1, start=-90, extent=180,
                        style="arc", outline=border, width=width)
        self.create_line(r, 1, w - r, 1, fill=border, width=width)
        self.create_line(r, h - 1, w - r, h - 1, fill=border, width=width)

    def _draw(self):
        self.delete("all")
        w, h = self._pxw(), self.HEIGHT

        if self._ghost:
            # Faint dashed "drop here" placeholder — no content, just a hint
            # that a chip will land in this slot.
            fill = _blend(CARD, CHIP_BG, 0.4)
            self._pill(fill, self._accent, width=1)
            self.create_text(w / 2, h / 2, text="⌄ drop here ⌄", fill=FAINT,
                             font=("Segoe UI", 8))
            return

        fill   = _shade(CHIP_BG, 1.35) if self._dragging else CHIP_BG
        border = BRIGHT_GOLD if self._dragging else self._accent
        self._pill(fill, border)

        # Circular portrait — full chip diameter, forming the pill's left cap.
        d  = self.HEIGHT
        cx = cy = d / 2
        if self._icon is not None:
            self.create_image(cx, cy, image=self._icon)
        else:
            av = _render_circle_image(d, fill=CHIP_BADGE)
            if av is not None:
                self._avatar_img = av
                self.create_image(cx, cy, image=av)
        ring = _render_circle_image(d, outline=border, outline_width=2)
        if ring is not None:
            self._ring_img = ring
            self.create_image(cx, cy, image=ring)
        elif self._icon is None:
            self.create_oval(1, 1, d - 1, d - 1, fill=CHIP_BADGE, outline=border)

        # Rank badge tucked in the portrait's bottom-right corner
        if self._rank:
            bd = 16
            bx, by = d - 7, h - 7
            badge = _render_circle_image(bd, fill=DARKER, outline=border,
                                         outline_width=1.4)
            if badge is not None:
                self._badge_img = badge
                self.create_image(bx, by, image=badge)
            else:
                self.create_oval(bx - bd / 2, by - bd / 2, bx + bd / 2,
                                 by + bd / 2, fill=DARKER, outline=border)
            self.create_text(bx, by, text=str(self._rank), fill=TEXT_BRIGHT,
                             font=("Segoe UI", 8, "bold"))

        # ── op.gg history for this champion, in the chip's right third ────────
        # (games played + win-rate over the past 6 months, all queues, for the
        #  summoner signed into the League client). Only drawn when the champion
        #  actually has recorded games — no games means a blank section, no text.
        if isinstance(self._stats, tuple):
            games, wins = self._stats
            sx = w - self._REMOVE_W - 6           # right edge of the stats block
            stats_left = w * 0.66                 # right third boundary
            # faint divider between name and stats
            self.create_line(stats_left, 7, stats_left, h - 7,
                             fill=_blend(CARD, border, 0.5))
            wr = round(100 * wins / games) if games else 0
            wr_c = GREEN if wr >= 50 else RED
            self.create_text(sx, h / 2 - 6, text=f"{wr}% WR", fill=wr_c,
                             font=("Segoe UI", 9, "bold"), anchor="e")
            self.create_text(sx, h / 2 + 7,
                             text=f"{games}g · {wins}w", fill=MUTED,
                             font=("Segoe UI", 8), anchor="e")

        # Champion name
        self.create_text(d + 8, h / 2, text=self._label, fill=TEXT_BRIGHT,
                         font=FONT_LABEL, anchor="w")

        # Remove "×"
        rx = w - self._REMOVE_W / 2 - 2
        self.create_text(rx, h / 2, text="✕",
                         fill=RED if self._hover_remove else FAINT,
                         font=("Segoe UI", 10, "bold"))


class ChampionList(tk.Frame):
    """A vertical stack of squishy ChampionChip tags with physically
    floating click-and-drag reordering: the dragged chip follows the cursor
    directly while its siblings smoothly slide out of the way to show where
    it will land. Supports dragging a chip out to a linked sibling list
    (see bind_cross) for cross-list moves, e.g. Pick Priority → Ban Priority.

    set_items() takes [(key, label), ...] in priority order (top = highest).
    on_reorder(new_key_order) fires once, on drop, only if the order changed.
    on_remove(key) fires when a chip's "×" is clicked."""

    GAP    = 6
    _TWEEN = 0.35   # fraction of remaining distance closed per animation tick

    def __init__(self, parent, accent, bg=CARD, get_icon=None, get_stats=None,
                 on_reorder=None, on_remove=None, autosize=False):
        super().__init__(parent, bg=bg)
        # Children use place(), so they never drive our own size. By default the
        # caller packs us fill="both", expand=True and we lay chips out within
        # that. With autosize=True we instead set our OWN height to fit the
        # chips (for use inside an autofit card, e.g. the permaban panel).
        self._accent     = accent
        self._bg         = bg
        self._get_icon   = get_icon
        self._get_stats  = get_stats
        self._on_reorder = on_reorder
        self._on_remove  = on_remove
        self._autosize   = autosize
        self._on_cross_move    = None
        self._on_cross_release = None
        self._chips: list[ChampionChip] = []
        self._drag          = None   # {"chip","moved","external","grab_dy","order"}
        self._press_remove  = None   # chip pending a remove-click
        self._ghost          = None
        self._ghost_index    = None
        self._ticker          = None

    # ── Public API used by RolePanel ────────────────────────────────────────
    def bind_cross(self, on_move, on_release):
        """on_move(key, label, x_root, y_root) — fires continuously while a
        chip is being dragged outside this list's own bounds.
        on_release(key, label, x_root, y_root) — fires once on drop."""
        self._on_cross_move    = on_move
        self._on_cross_release = on_release

    def contains_point(self, x_root, y_root) -> bool:
        x0, y0 = self.winfo_rootx(), self.winfo_rooty()
        return (x0 <= x_root <= x0 + self.winfo_width() and
                y0 <= y_root <= y0 + self.winfo_height())

    def local_index_for_y(self, y_root) -> int:
        local_y = y_root - self.winfo_rooty()
        for i in range(len(self._chips)):
            if local_y < i * (ChampionChip.HEIGHT + self.GAP) + ChampionChip.HEIGHT / 2:
                return i
        return len(self._chips)

    def show_incoming_ghost(self, y_root):
        idx = self.local_index_for_y(y_root)
        if self._ghost is not None and self._ghost_index == idx:
            return
        self._ghost_index = idx
        if self._ghost is None:
            self._ghost = ChampionChip(self, "__ghost__", "", self._accent, bg=self._bg)
            self._ghost.set_ghost(True)
        self._relayout()

    def hide_incoming_ghost(self):
        if self._ghost is not None:
            g = self._ghost
            self._ghost = None
            self._ghost_index = None
            g.destroy()
            self._relayout()

    # ── Populate ─────────────────────────────────────────────────────────────
    def set_items(self, items):
        self._stop_ticker()
        self._drag = None
        if self._ghost is not None:
            self._ghost.destroy()
            self._ghost = None
        for c in self._chips:
            c.destroy()
        self._chips = []
        for key, label in items:
            icon  = self._get_icon(key) if self._get_icon else None
            stats = self._get_stats(key) if self._get_stats else None
            chip = ChampionChip(self, key, label, self._accent, bg=self._bg,
                                icon=icon, stats=stats)
            chip.bind("<ButtonPress-1>",   lambda e, c=chip: self._on_press(c, e))
            chip.bind("<B1-Motion>",       lambda e, c=chip: self._on_drag(c, e))
            chip.bind("<ButtonRelease-1>", lambda e, c=chip: self._on_release(c, e))
            chip.bind("<Motion>",          lambda e, c=chip: self._on_hover(c, e))
            self._chips.append(chip)
        self._update_ranks()
        self._relayout(animate=False)
        self.update_idletasks()

    def _update_ranks(self):
        for i, chip in enumerate(self._chips):
            chip.set_rank(i + 1)

    # ── Layout / animation ──────────────────────────────────────────────────
    def _total_height(self, n=None):
        n = len(self._chips) if n is None else n
        return max(ChampionChip.HEIGHT,
                   n * (ChampionChip.HEIGHT + self.GAP) - self.GAP) if n else ChampionChip.HEIGHT

    def _relayout(self, animate=True, skip=None):
        seq = list(self._chips)
        if self._ghost is not None:
            seq.insert(min(self._ghost_index, len(seq)), self._ghost)
        for i, c in enumerate(seq):
            y = i * (ChampionChip.HEIGHT + self.GAP)
            c._target_y = y
            if c is skip:
                continue
            if self._drag and self._drag["chip"] is c:
                continue   # currently floating under direct cursor control
            if c is self._ghost or not animate:
                c._cur_y = y
                c.place(x=0, y=y, relwidth=1.0, height=ChampionChip.HEIGHT)
        if self._autosize:
            # Drive our own height so an autofit parent card sizes to the chips.
            n = len(seq)
            self.config(height=(n * (ChampionChip.HEIGHT + self.GAP)
                                if n else 0))
        if animate:
            self._start_ticker()

    def _start_ticker(self):
        if self._ticker is None:
            self._tick()

    def _stop_ticker(self):
        if self._ticker is not None:
            self.after_cancel(self._ticker)
            self._ticker = None

    def _tick(self):
        moving = False
        for c in self._chips:
            if self._drag and self._drag["chip"] is c:
                continue
            if abs(c._target_y - c._cur_y) < 0.5:
                if c._cur_y != c._target_y:
                    c._cur_y = c._target_y
                    c.place(x=0, y=int(c._cur_y), relwidth=1.0, height=ChampionChip.HEIGHT)
                continue
            moving = True
            c._cur_y += (c._target_y - c._cur_y) * self._TWEEN
            c.place(x=0, y=int(c._cur_y), relwidth=1.0, height=ChampionChip.HEIGHT)
        self._ticker = self.after(16, self._tick) if (moving or self._drag) else None

    def _reorder_from_float(self, chip, local_y):
        """While `chip` floats freely at `local_y` (its top-left), recompute
        self._chips order so the other chips animate to make room around it.

        Deliberately rank-based rather than compared against siblings'
        current _target_y: those can be transiently stale (e.g. still
        reflecting last frame's gap-inclusive layout) on the very first
        motion event of a drag, which produced off-by-one boundary glitches
        on large/fast jumps. Assuming `others` re-pack back-to-back from
        slot 0 and asking "which of those slots does the float's top align
        closest to" is self-consistent regardless of prior layout state."""
        others = [c for c in self._chips if c is not chip]
        slot = ChampionChip.HEIGHT + self.GAP
        insert_at = max(0, min(len(others), round(local_y / slot)))
        new_order = others[:insert_at] + [chip] + others[insert_at:]
        if new_order != self._chips:
            self._chips = new_order
            self._update_ranks()
            self._relayout(skip=chip)

    # ── Interaction ──────────────────────────────────────────────────────────
    def _on_hover(self, chip, event):
        if self._drag is None:
            chip.set_hover_remove(chip.hit_remove(event.x))

    def _on_press(self, chip, event):
        if chip.hit_remove(event.x):
            self._press_remove = chip
            return
        self._drag = {"chip": chip, "moved": False, "external": False,
                      "grab_dy": event.y, "order": [c.key for c in self._chips]}
        chip.set_dragging(True)
        # Canvas shadows BOTH .lift() and .tkraise() with the canvas-item
        # tag_raise() — call Misc's version directly to actually raise the
        # widget itself in its parent's stacking order.
        tk.Misc.tkraise(chip)
        self._start_ticker()

    def _on_drag(self, chip, event):
        d = self._drag
        if not d or d["chip"] is not chip:
            return
        d["moved"] = True
        chip.set_hover_remove(False)
        xr, yr = event.x_root, event.y_root

        if self.contains_point(xr, yr):
            if d["external"]:
                d["external"] = False
                if self._on_cross_move:
                    self._on_cross_move(chip.key, chip._label, xr, yr)  # tells RolePanel to hide flying/ghost
            local_y = yr - self.winfo_rooty() - d["grab_dy"]
            local_y = max(0, min(local_y, self._total_height() - ChampionChip.HEIGHT))
            chip._cur_y = chip._target_y = local_y
            chip.place(x=0, y=int(local_y), relwidth=1.0, height=ChampionChip.HEIGHT)
            self._reorder_from_float(chip, local_y)
        else:
            if not d["external"]:
                d["external"] = True
                chip.place_forget()
                self._relayout(skip=chip)
            if self._on_cross_move:
                self._on_cross_move(chip.key, chip._label, xr, yr)

    def _on_release(self, chip, event):
        if self._press_remove is chip:
            if chip.hit_remove(event.x) and self._on_remove:
                self._on_remove(chip.key)
            self._press_remove = None
            return

        d = self._drag
        if not d or d["chip"] is not chip:
            return
        was_external = d["external"]
        xr, yr = event.x_root, event.y_root
        self._drag = None
        self._stop_ticker()

        if was_external:
            if self._on_cross_release:
                self._on_cross_release(chip.key, chip._label, xr, yr)
            # A successful cross-list drop rebuilds this list via App's
            # refresh_list (the chip no longer exists) — a cancelled one
            # leaves our model untouched, so just restore this chip's view.
            try:
                if self.winfo_exists():
                    self._relayout()
            except tk.TclError:
                pass
            return

        chip.set_dragging(False)
        new_order = [c.key for c in self._chips]
        self._relayout()
        if new_order != d["order"] and self._on_reorder:
            self._on_reorder(new_order)
        chip.set_hover_remove(chip.hit_remove(event.x))


# ── GUI ───────────────────────────────────────────────────────────────────────
class RolePanel:
    """The pick + ban list editor for a single role."""

    def __init__(self, parent: tk.Widget, role: str, app: "App", aram: bool = False):
        self._role = role
        self._app  = app
        self._widgets: dict = {}
        self._flying = None   # shared "chip crossing between lists" overlay

        self._wrap = wrap = tk.Frame(parent, bg=DARK)
        wrap.pack(fill="both", expand=True, padx=24, pady=(6, 16))
        if aram:
            # ARAM: one deeper list — no bans, no positions. The top of the
            # list is what the tool swaps to first when it shows on the bench.
            wrap.columnconfigure(0, weight=1)
            wrap.rowconfigure(0, weight=1)
            self._build_side(
                wrap, 0, "picks", "ARAM Priority", TEAL, full=True,
                cap=MAX_ARAM_ITEMS,
                hint=("Top = swapped to first  ·  the tool takes the best listed "
                      "champion off the bench, and rerolls only when nothing "
                      "listed is in hand or on the bench"))
            return
        wrap.columnconfigure(0, weight=1, uniform="rp")
        wrap.columnconfigure(1, weight=1, uniform="rp")
        wrap.rowconfigure(0, weight=1)

        picks = self._build_side(wrap, 0, "picks", "Pick Priority", TEAL)
        bans  = self._build_side(wrap, 1, "bans",  "Ban Priority",  RED)
        self._link_cross(picks, bans, "picks", "bans", RED)
        self._link_cross(bans, picks, "bans", "picks", TEAL)

    # ── Cross-list drag (Pick Priority ↔ Ban Priority) ─────────────────────────
    def _link_cross(self, src: "ChampionList", dst: "ChampionList",
                    src_key: str, dst_key: str, dst_accent: str):
        def on_move(cid, label, xr, yr):
            if dst.contains_point(xr, yr):
                self._show_flying(label, dst_accent, xr, yr)
                dst.show_incoming_ghost(yr)
            else:
                self._hide_flying()
                dst.hide_incoming_ghost()

        def on_release(cid, label, xr, yr):
            self._hide_flying()
            dst.hide_incoming_ghost()
            if dst.contains_point(xr, yr):
                idx = dst.local_index_for_y(yr)
                self._app.move_between_lists(self._role, src_key, dst_key, cid, idx)

        src.bind_cross(on_move, on_release)

    def _show_flying(self, label, accent, x_root, y_root):
        if self._flying is None:
            self._flying = ChampionChip(self._wrap, "__flying__", label, accent, bg=DARK)
            self._flying.set_dragging(True)
        else:
            self._flying._label  = label
            self._flying._accent = accent
        lx = x_root - self._wrap.winfo_rootx() - 100
        ly = y_root - self._wrap.winfo_rooty() - ChampionChip.HEIGHT // 2
        self._flying.place(x=lx, y=ly, width=220, height=ChampionChip.HEIGHT)
        self._flying._draw()
        tk.Misc.tkraise(self._flying)   # Canvas shadows tkraise() with tag_raise

    def _hide_flying(self):
        if self._flying is not None:
            self._flying.place_forget()

    def _build_side(self, parent, col: int, list_key: str,
                    title: str, accent: str, hint: str = "Top = highest priority",
                    cap: int = MAX_PRIORITY_ITEMS, full: bool = False):
        role  = self._role
        app   = self._app

        card = HexCard(parent, fill=CARD, border=CARD_BORDER)
        card.grid(row=0, column=col, sticky="nsew",
                  padx=(0, 0) if full else ((0, 6) if col == 0 else (6, 0)))
        container = card.body

        hdr = tk.Frame(container, bg=CARD)
        hdr.pack(fill="x", padx=14, pady=(12, 0))
        dia = tk.Canvas(hdr, width=11, height=11, bg=CARD,
                        highlightthickness=0, bd=0)
        dia.create_polygon(5, 0, 11, 5, 5, 11, 0, 5, fill=accent, outline=accent)
        dia.pack(side="left", padx=(0, 8), pady=(3, 0))
        tk.Label(hdr, text=title.upper(), bg=CARD, fg=accent,
                 font=FONT_SECTION).pack(side="left")
        tk.Label(container, text=hint, bg=CARD, fg=FAINT, font=FONT_HINT,
                 wraplength=640, justify="left").pack(anchor="w", padx=14)

        champ_list = ChampionList(
            container, accent, bg=CARD, get_icon=app.get_champ_icon,
            # op.gg history is shown on picks only — not bans.
            get_stats=(app.get_champ_stats if list_key == "picks" else None),
            on_reorder=lambda order, r=role, k=list_key: app.reorder_items(r, k, order),
            on_remove=lambda cid, r=role, k=list_key: app.remove_item(r, k, cid),
        )
        champ_list.pack(fill="both", expand=True, padx=14, pady=(6, 2))
        self._widgets[f"{list_key}_lb"] = champ_list

        # Champion search / add
        add_row = tk.Frame(container, bg=CARD)
        add_row.pack(fill="x", padx=14, pady=(10, 12))

        tk.Label(add_row, text="Add:", bg=CARD, fg=TEXT,
                 font=FONT_SMALL).pack(side="left")

        entry_var = tk.StringVar()
        self._widgets[f"{list_key}_ev"] = entry_var

        entry = tk.Entry(add_row, textvariable=entry_var,
                         bg=FIELD_BG, fg=WHITE, insertbackground=WHITE,
                         relief="flat", width=16, font=FONT_SMALL,
                         highlightthickness=1, highlightbackground=EDGE_GOLD,
                         highlightcolor=GOLD)
        entry.pack(side="left", padx=6, ipady=3)

        # Autocomplete listbox (shown below entry, hidden when empty)
        ac_lb = tk.Listbox(container, bg=FIELD_BG, fg=WHITE,
                           selectbackground=accent, selectforeground=WHITE,
                           relief="flat", height=5, font=FONT_SMALL,
                           highlightthickness=1, highlightbackground=EDGE_GOLD)
        self._widgets[f"{list_key}_ac"] = ac_lb

        # Capture for closures
        _ev       = entry_var
        _ac       = ac_lb
        _role     = role
        _list_key = list_key

        def _do_add(name: str = ""):
            n   = (name or _ev.get()).strip()
            cid = app.ddragon.find_id(n)
            if cid is None:
                app.log(f"Unknown champion: {n!r}")
                return
            lst = app.cfg["roleChampions"][_role][_list_key]
            if cid not in lst:
                lst.insert(0, cid)                       # newest goes to the top
                bumped = None
                if len(lst) > cap:                       # keep only the top N
                    bumped = lst.pop(cap)
                save_config(app.cfg)       # persist immediately
                app.refresh_list(_role, _list_key)
                app.request_icon_prefetch()
                app.log(
                    f"Added {app.ddragon.name(cid)} to the top of "
                    f"{ROLE_LABEL[_role]} {_list_key[:-1]} list"
                )
                if bumped is not None:
                    app.log(f"{ROLE_LABEL[_role]} {_list_key[:-1]} list capped at "
                            f"{cap} — removed {app.ddragon.name(bumped)}.")
            _ev.set("")
            _ac.pack_forget()

        def _ac_update(*_):
            q = _ev.get().lower()
            _ac.delete(0, "end")
            if not q:
                _ac.pack_forget()
                return
            hits = [n for n in app.ddragon.all_display_names()
                    if q in n.lower()][:6]
            if not hits:
                _ac.pack_forget()
                return
            for h in hits:
                _ac.insert("end", "  " + h)
            _ac.pack(fill="x", padx=14, pady=(0, 8))

        def _ac_select(_evt):
            sel = _ac.curselection()
            if sel:
                _do_add(name=_ac.get(sel[0]).strip())

        entry_var.trace_add("write", _ac_update)
        ac_lb.bind("<<ListboxSelect>>", _ac_select)
        entry.bind("<Return>", lambda _: _do_add())

        tk.Button(add_row, text="＋", bg=accent, fg=WHITE, width=3,
                  activebackground=_shade(accent, 1.2), command=_do_add,
                  **BTN_STYLE).pack(side="left")

        return champ_list

    def get_champ_list(self, list_key: str) -> ChampionList:
        return self._widgets[f"{list_key}_lb"]


class OpGGDialog(tk.Toplevel):
    """Dialog that fetches op.gg champion stats and auto-fills pick/ban lists."""

    def __init__(self, app: "App"):
        super().__init__(app)
        self._app      = app
        self._summoner = None   # (game_name, tag_line, region) once detected
        self.title("op.gg Auto-fill")
        self.configure(bg=DARK)
        self.resizable(False, False)
        self.grab_set()

        tk.Label(self, text="Summoner (from League Client):", bg=DARK, fg=TEXT,
                 font=("Segoe UI", 10)).pack(padx=20, pady=(20, 4), anchor="w")

        self._lbl_summoner = tk.Label(self, text="Detecting…", bg=DARK, fg=TEXT,
                                      font=("Segoe UI", 10, "bold"), wraplength=420)
        self._lbl_summoner.pack(padx=20, pady=(0, 10), anchor="w")

        opts = tk.Frame(self, bg=DARK)
        opts.pack(padx=20, pady=(0, 10), anchor="w")
        self._do_picks = tk.BooleanVar(value=True)
        self._do_bans  = tk.BooleanVar(value=True)
        tk.Checkbutton(opts, text="Fill picks  (your ranked stats, then mastery)",
                       variable=self._do_picks, bg=DARK, fg=TEXT,
                       activebackground=DARK, selectcolor=PANEL).pack(
            side="left", padx=(0, 12))
        tk.Checkbutton(opts, text="Fill bans  (meta suggestions)",
                       variable=self._do_bans, bg=DARK, fg=TEXT,
                       activebackground=DARK, selectcolor=PANEL).pack(side="left")

        btn_row = tk.Frame(self, bg=DARK)
        btn_row.pack(padx=20, pady=(0, 10))
        self._btn_fetch = tk.Button(btn_row, text="Fetch & Fill", bg=GOLD, fg="#000",
                                    activebackground=GOLD, command=self._go,
                                    state="disabled", **BTN_STYLE)
        self._btn_fetch.pack(side="left", padx=(0, 8))
        tk.Button(btn_row, text="Cancel", bg=PANEL, fg=TEXT,
                  activebackground=PANEL, command=self.destroy,
                  **BTN_STYLE).pack(side="left")

        self._lbl_status = tk.Label(self, text="", bg=DARK, fg=TEXT,
                                    font=("Segoe UI", 9), wraplength=420)
        self._lbl_status.pack(padx=20, pady=(0, 16))

        threading.Thread(target=self._detect, daemon=True).start()

    def _detect(self):
        lcu = self._app._lcu
        try:
            if not lcu._sess:
                raise RuntimeError("League Client not running")
            r = lcu.get("/lol-summoner/v1/current-summoner")
            if r.status_code != 200:
                raise RuntimeError("Could not read summoner from client")
            d = r.json()
            game_name = d.get("gameName") or d.get("displayName", "")
            tag_line  = d.get("tagLine", "")
            region    = "na"
            try:
                rr = lcu.get("/riotclient/region-locale")
                if rr.status_code == 200:
                    region = rr.json().get("webRegion", "NA").lower()
            except Exception:
                pass
            self._summoner = (game_name, tag_line, region)
            label = f"{game_name}#{tag_line}  ({region.upper()})"
            self.after(0, lambda: (
                self._lbl_summoner.config(text=label, fg=GOLD),
                self._btn_fetch.config(state="normal"),
            ))
        except Exception as e:
            msg = str(e)
            self.after(0, lambda: self._lbl_summoner.config(text=msg, fg=RED))

    def _set_status(self, msg: str, color: str = TEXT):
        self.after(0, lambda: self._lbl_status.config(text=msg, fg=color))

    def _go(self):
        if not self._summoner:
            return
        self._lbl_status.config(text="Fetching data…", fg=TEXT)
        self._btn_fetch.config(state="disabled")
        threading.Thread(
            target=self._run,
            args=(*self._summoner, self._do_picks.get(), self._do_bans.get()),
            daemon=True,
        ).start()

    def _run(self, game_name: str, tag_line: str, region: str,
             do_picks: bool, do_bans: bool):
        result = self._app._opgg_fetch(game_name, tag_line, region, self._set_status)
        if result is not None:
            rows, champ_role, mastery_by_id = result
            self.after(0, lambda: self._app._opgg_apply(
                rows, champ_role, mastery_by_id, do_picks, do_bans, self))
        else:
            self.after(0, lambda: self._btn_fetch.config(state="normal"))


# ── Local REST API (Stream Deck, home-automation, etc.) ──────────────────────
def _make_api_handler(app):
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  self._handle()
        def do_POST(self): self._handle()

        def _handle(self):
            path = self.path.split("?")[0].rstrip("/") or "/"
            if path == "/ready-up":
                app.after(0, app._toggle_party_ready)
                self._respond({"ok": True, "action": "ready-up"})
            elif path == "/accept":
                def _do():
                    try: app._lcu.post("/lol-matchmaking/v1/ready-check/accept")
                    except Exception: pass
                threading.Thread(target=_do, daemon=True).start()
                self._respond({"ok": True, "action": "accept"})
            elif path == "/build-overlay":
                app.after(0, app._toggle_build_overlay)
                self._respond({"ok": True, "action": "build-overlay"})
            elif path == "/status":
                eng = app._engine
                self._respond({
                    "phase":         getattr(eng, "_last_phase",    ""),
                    "game_mode":     getattr(eng, "game_mode",      ""),
                    "ready":         getattr(eng, "_i_am_ready",    False),
                    "ready_count":   getattr(eng, "_ready_count",   0),
                    "present_count": getattr(eng, "_present_count", 0),
                })
            else:
                self.send_response(404)
                self.end_headers()

        def _respond(self, data):
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", len(body))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_): pass

    return _Handler


def _start_local_api(app, port: int):
    try:
        srv = HTTPServer(("127.0.0.1", port), _make_api_handler(app))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        app.log(
            f"Stream Deck API → http://127.0.0.1:{port}"
            f"  (GET /ready-up  /accept  /build-overlay  /status)"
        )
    except OSError as e:
        app.log(f"[api] Could not bind port {port}: {e}")


# ── Always-on-top overlay ─────────────────────────────────────────────────────
class LCUOverlay:
    """Frameless always-on-top button that floats over the League client window.
    Shows FIND MATCH in lobby and ACCEPT during a ready check.
    Drag to reposition."""

    _LCU_CLASS = "RCLIENT"   # LeagueClientUx window class

    def __init__(self, app: "App"):
        self._app         = app
        self._phase       = ""
        self._drag_x      = self._drag_y = 0
        self._dragged     = False
        self._rel_x       = None   # overlay offset from LCU top-left (logical px)
        self._rel_y       = None   # None = not yet placed
        self._hwnd_cache  = None   # cached LCU hwnd for use during drag

        win = tk.Toplevel(app)
        win.withdraw()
        win.overrideredirect(True)
        win.wm_attributes("-topmost", True)
        win.wm_attributes("-transparentcolor", "#010A13")
        win.configure(bg="#010A13")

        btn = tk.Canvas(win, bg="#010A13", highlightthickness=0,
                        cursor="hand2", width=220, height=53)
        btn.pack(fill="both", expand=True, padx=1, pady=1)

        for w in (win, btn):
            w.bind("<ButtonPress-1>",  self._drag_start)
            w.bind("<B1-Motion>",      self._drag_move)
        btn.bind("<ButtonRelease-1>", lambda e: (not self._dragged) and self._click())
        btn.bind("<Enter>", lambda e: self._btn_set_hover(True))
        btn.bind("<Leave>", lambda e: self._btn_set_hover(False))

        self._win           = win
        self._btn           = btn
        self._btn_label     = ""
        self._btn_style     = "find"
        self._btn_prev_style = "find"
        self._btn_hover     = False
        self._btn_small     = False
        self._btn_shown     = None   # 4-tuple of colours currently rendered
        self._btn_anim      = None   # pending after() id for the colour morph
        self._ct_state      = None   # "clickable" | "passthrough" | "hidden"
        self._ct_lmb_was    = False
        self._ct_hide_until = 0.0
        self._click_grace   = 0.0    # suppress self-foreground hide right after a click
        self._tick()
        self._ct_poll()

    # ── League client window ──────────────────────────────────────────────────
    @staticmethod
    def _find_lcu():
        # Try known class name first
        hwnd = ctypes.windll.user32.FindWindowW(LCUOverlay._LCU_CLASS, None)
        if hwnd:
            return hwnd
        # Fall back: find the largest visible window owned by LeagueClientUx.exe
        result: list = []
        _Proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
        def _cb(hwnd, _):
            if not ctypes.windll.user32.IsWindowVisible(hwnd):
                return True
            pid = ctypes.wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            try:
                if "LeagueClientUx" in psutil.Process(pid.value).name():
                    r = ctypes.wintypes.RECT()
                    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
                    result.append(((r.right - r.left) * (r.bottom - r.top), hwnd))
            except Exception:
                pass
            return True
        ctypes.windll.user32.EnumWindows(_Proc(_cb), 0)
        return max(result, default=(0, None))[1]

    @staticmethod
    def _lcu_rect(hwnd):
        r = ctypes.wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r))
        return r

    @staticmethod
    def _dpi_scale():
        try:
            hdc = ctypes.windll.user32.GetDC(0)
            dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)  # LOGPIXELSX
            ctypes.windll.user32.ReleaseDC(0, hdc)
            return dpi / 96.0
        except Exception:
            return 1.0

    # ── phase + visibility ────────────────────────────────────────────────────
    def set_phase(self, phase: str):
        self._phase = phase
        self._traced_refresh()

    # ── Click-through / auto-hide management ─────────────────────────────────
    _GWL_EXSTYLE       = -20
    _WS_EX_TRANSPARENT = 0x00000020
    # WS_EX_NOACTIVATE: the overlay receives mouse clicks but never becomes the
    # foreground window, so clicking Ready Up can't steal focus from League and
    # spuriously trip the "our own window is in front → hide" rule in _refresh.
    _WS_EX_NOACTIVATE  = 0x08000000

    def _ct_update(self, state: str):
        """Apply one of three states to the overlay window:
        'clickable'   — fully visible, receives mouse events
        'passthrough' — fully visible, clicks fall through to League client
        'hidden'      — invisible and click-through (role selection in progress)
        """
        if state == self._ct_state:
            return
        self._ct_state = state
        user32 = ctypes.windll.user32
        hwnd   = self._win.winfo_id()
        base   = user32.GetWindowLongW(hwnd, self._GWL_EXSTYLE) | self._WS_EX_NOACTIVATE
        if state == "clickable":
            new_style, alpha = base & ~self._WS_EX_TRANSPARENT, 1.0
        elif state == "passthrough":
            new_style, alpha = base | self._WS_EX_TRANSPARENT, 1.0
        else:  # hidden
            new_style, alpha = base | self._WS_EX_TRANSPARENT, 0.0
        user32.SetWindowLongW(hwnd, self._GWL_EXSTYLE, new_style)
        # Commit the ex-style change. WS_EX_NOACTIVATE is cached until the frame
        # is recalculated, so without SWP_FRAMECHANGED the overlay would still
        # steal foreground on the first click. The window is frameless, so this
        # has no visible cost.
        _SWP = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020  # NOSIZE|NOMOVE|NOZORDER|NOACTIVATE|FRAMECHANGED
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, _SWP)
        self._win.wm_attributes("-alpha", alpha)
        if state != "clickable":
            self._btn_set_hover(False)

    # Proportional region of the LCU window that contains the role-select button
    # (the asterisk * at the bottom of the lobby, right of Find Match).
    # Values are (x0, y0, x1, y1) as fractions of the LCU window size.
    # Derived from screenshot: button sits at ~54 % across, ~95 % down.
    _ROLE_ZONE = (0.46, 0.88, 0.62, 1.00)

    def _ct_poll(self):
        """Poll at 80ms:
        - Hide when user clicks the role-select button in the LCU window.
        - Pass mouse events through to LCU when cursor is not over the overlay.
        - Become fully interactive when cursor is over the overlay.
        """
        if self._win.state() != "withdrawn":
            try:
                user32 = ctypes.windll.user32

                # Cursor position — physical screen pixels
                pt = ctypes.wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                cx, cy = pt.x, pt.y

                # Overlay bounds — physical screen pixels via GetWindowRect
                ov_rect = ctypes.wintypes.RECT()
                user32.GetWindowRect(self._win.winfo_id(), ctypes.byref(ov_rect))
                over = (ov_rect.left <= cx <= ov_rect.right and
                        ov_rect.top  <= cy <= ov_rect.bottom)

                # Role-select zone — proportional to LCU window
                in_role_zone = False
                lcu_hwnd = self._find_lcu()
                if lcu_hwnd:
                    lcu_rect = ctypes.wintypes.RECT()
                    user32.GetWindowRect(lcu_hwnd, ctypes.byref(lcu_rect))
                    lx, ly = lcu_rect.left, lcu_rect.top
                    lw = lcu_rect.right  - lcu_rect.left
                    lh = lcu_rect.bottom - lcu_rect.top
                    x0, y0, x1, y1 = self._ROLE_ZONE
                    in_role_zone = (lx + int(lw * x0) <= cx <= lx + int(lw * x1) and
                                    ly + int(lh * y0) <= cy <= ly + int(lh * y1))

                lmb     = bool(user32.GetAsyncKeyState(0x01) & 0x8000)
                was_lmb = self._ct_lmb_was
                self._ct_lmb_was = lmb

                # Click in role zone (but not on the overlay itself) → hide for 3 s
                if lmb and not was_lmb and in_role_zone and not over:
                    self._ct_hide_until = time.monotonic() + 3.0

                if time.monotonic() < self._ct_hide_until:
                    self._ct_update("hidden")
                elif over:
                    self._ct_update("clickable")
                else:
                    self._ct_update("passthrough")
            except Exception:
                pass
        self._app.after(80, self._ct_poll)

    # ── Refresh loop ──────────────────────────────────────────────────────────
    def _tick(self):
        self._traced_refresh()
        # Faster tick in graph mode for smooth scrolling; slower otherwise
        delay = 600
        self._app.after(delay, self._tick)

    def _traced_refresh(self):
        """_refresh, with its trace going to the debug log only when it
        differs from the last one: unchanged, it used to add ~1 MB an hour
        (2026-12-09)."""
        self._trace = []
        try:
            self._refresh()
        finally:
            if self._trace != getattr(self, "_last_trace", None):
                for line in self._trace:
                    _dbg(line)
                self._last_trace = self._trace

    def _refresh(self):
        phase = self._phase
        self._trace.append(f"refresh: phase={phase!r}")
        if not self._app.cfg.get("overlayEnabled", True):
            self._win.withdraw()
            self._trace.append("refresh: withdraw (overlay disabled)")
            return
        if phase not in ("Lobby", "Matchmaking", "ReadyCheck"):
            self._win.withdraw()
            self._trace.append("refresh: withdraw (bad phase)")
            return
        hwnd = self._find_lcu()
        if not hwnd or ctypes.windll.user32.IsIconic(hwnd):
            self._win.withdraw()
            self._trace.append("refresh: withdraw (no hwnd or iconic)")
            return

        # Hide if another app's window is covering the centre of the League client.
        # This lets the overlay stay visible when League is on a second monitor or
        # beside a smaller window, while hiding it when League is behind a full-screen
        # or large foreground window.
        user32       = ctypes.windll.user32
        fg           = user32.GetForegroundWindow()
        overlay_hwnd = self._win.winfo_id()

        # Tk wraps the overlay Toplevel, so GetForegroundWindow() returns the
        # wrapper HWND while winfo_id() returns the inner child — they differ.
        # Compare top-level roots so the overlay's OWN window (which becomes
        # foreground when you click Ready Up) is never mistaken for the main
        # tool window and never triggers a hide.
        _GA_ROOT = 2
        user32.GetAncestor.restype  = ctypes.c_void_p
        user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        overlay_root = user32.GetAncestor(overlay_hwnd, _GA_ROOT)
        fg_root      = user32.GetAncestor(fg, _GA_ROOT) if fg else None
        is_overlay   = (overlay_root is not None and fg_root == overlay_root)

        if (fg and fg != hwnd and not is_overlay
                and time.monotonic() >= self._click_grace):
            # A window that isn't League and isn't our overlay is in front.
            # The LOL Client Tool's own UI is treated like any other window: it
            # only hides the overlay if it actually covers League's centre (the
            # check below), not merely by being focused.
            fg_pid = ctypes.wintypes.DWORD()
            user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid))

            # If the foreground window belongs to the League client's OWN
            # process, the user is looking at League — even if it's a second
            # League window that isn't the exact handle _find_lcu() returned.
            # Never treat that as a covering app (otherwise clicking League can
            # blink the overlay out for a couple of refresh cycles).
            league_pid = ctypes.wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(league_pid))
            if fg_pid.value != league_pid.value:
                # Otherwise hide only when another app covers League's centre.
                lc_rect = ctypes.wintypes.RECT()
                fg_rect = ctypes.wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(lc_rect))
                user32.GetWindowRect(fg,   ctypes.byref(fg_rect))
                lc_cx = (lc_rect.left + lc_rect.right)  // 2
                lc_cy = (lc_rect.top  + lc_rect.bottom) // 2
                if (fg_rect.left <= lc_cx <= fg_rect.right and
                        fg_rect.top <= lc_cy <= fg_rect.bottom):
                    self._win.withdraw()
                    self._trace.append("refresh: withdraw (fg window covering league centre)")
                    return

        relay_on   = bool(getattr(self._app, "_relay_connected", False))
        ready_up   = bool(self._app.cfg.get("readyUpEnabled", True))
        ping       = getattr(self._app, "_ping_val", None)
        ping_s     = f"  {ping}ms" if ping is not None else "  ---ms"
        eng        = self._app._engine
        party_size = getattr(eng, "_party_size", 0)
        self._trace.append(f"refresh: relay_on={relay_on} ready_up={ready_up} ping={ping} party_size={party_size}")

        if phase == "ReadyCheck":
            self._win.withdraw()
            self._trace.append("refresh: withdraw (ReadyCheck)")
            return

        # Hide when not in a lobby — applies regardless of relay status.
        if party_size == 0:
            self._win.withdraw()
            self._trace.append("refresh: withdraw (party_size=0, not in lobby)")
            return

        if not relay_on or not ready_up:
            # In a lobby but relay off or feature disabled — small ping only.
            self._set_btn(f"{ping}ms" if ping is not None else "---ms",
                          "find", small=True)
            self._trace.append("refresh: show small ping (relay off or ready_up off)")
        else:
            rc    = getattr(eng, "_ready_count",  0)
            pc    = getattr(eng, "_present_count", 0)
            i_rdy = getattr(eng, "_i_am_ready",   False)
            self._trace.append(f"refresh: party_size={party_size} pc={pc} rc={rc}")
            if party_size >= 2 and pc > 1:
                # Multi-person party with at least one other tool user.
                self._set_btn(f"READY UP  [{rc}/{pc}]{ping_s}",
                              "ready" if i_rdy else "notready")
                self._trace.append(f"refresh: show READY UP [{rc}/{pc}]")
            else:
                # Solo in lobby OR in party but no other tool users.
                self._set_btn(f"{ping}ms" if ping is not None else "---ms",
                              "find", small=True)
                self._trace.append(f"refresh: show small ping (party_size={party_size} pc={pc})")

        rect  = self._lcu_rect(hwnd)
        scale = self._dpi_scale()
        lx = int(rect.left  / scale)
        ly = int(rect.top   / scale)
        lw = int((rect.right  - rect.left) / scale)
        lh = int((rect.bottom - rect.top)  / scale)

        self._hwnd_cache = hwnd

        # Always size from the button — canvas overlays it via place so they
        # share the exact same pixel footprint.
        self._win.update_idletasks()
        if self._btn_small:
            ow = max(self._win.winfo_reqwidth(),  68)
            oh = max(self._win.winfo_reqheight(),  32)
        else:
            ow = max(self._win.winfo_reqwidth(),  192)
            oh = max(self._win.winfo_reqheight(),  53)

        if self._btn_small:
            # Small ping button: always formula-placed, not saved.
            # Centre X matches the big button; Y sits just above "Autofill Protected".
            sx = int(lw * 0.829) // 2 - ow // 2
            sy = int(lh * 0.865) - oh - 4
            new_geom = f"{ow}x{oh}+{lx + sx}+{ly + sy}"
        else:
            if self._rel_x is None:
                saved_x = self._app.cfg.get("overlayRelX")
                saved_y = self._app.cfg.get("overlayRelY")
                if saved_x is not None and saved_y is not None:
                    self._rel_x = int(saved_x)
                    self._rel_y = int(saved_y)
                else:
                    self._rel_x = int(lw * 0.829 - ow) // 2
                    self._rel_y = int(lh * 0.873) - oh // 2
            new_geom = f"{ow}x{oh}+{lx + self._rel_x}+{ly + self._rel_y}"

        if new_geom != getattr(self, "_last_geom", None):
            self._last_geom = new_geom
            self._win.geometry(new_geom)
        if self._win.state() == "withdrawn":
            self._ct_state = None   # force style re-apply after hiding
            self._win.deiconify()

    # ── LCU actions ───────────────────────────────────────────────────────────
    def _click(self):
        if self._dragged:
            self._dragged = False
            return
        if self._btn_small:
            return
        # Clicking briefly disturbs focus/z-order; give it time to settle back
        # on League before the refresh loop is allowed to hide the overlay again.
        self._click_grace = time.monotonic() + 2.0
        lcu:  "LCU" = self._app._lcu
        phase = self._phase
        hwnd  = self._find_lcu()
        def _do():
            try:
                if phase == "ReadyCheck":
                    lcu.post("/lol-matchmaking/v1/ready-check/accept")
                elif phase in ("Lobby", "Matchmaking"):
                    self._app._toggle_party_ready()
            except Exception:
                pass
            # Return focus to the League client so the overlay stays visible
            if hwnd:
                ctypes.windll.user32.SetForegroundWindow(hwnd)
        threading.Thread(target=_do, daemon=True).start()

    # ── drag to reposition ────────────────────────────────────────────────────
    def _drag_start(self, event):
        self._drag_x  = event.x_root - self._win.winfo_x()
        self._drag_y  = event.y_root - self._win.winfo_y()
        self._dragged = False

    def _drag_move(self, event):
        self._dragged = True
        nx = event.x_root - self._drag_x
        ny = event.y_root - self._drag_y
        self._win.geometry(f"+{nx}+{ny}")
        hwnd = self._hwnd_cache
        if hwnd:
            rect  = self._lcu_rect(hwnd)
            scale = self._dpi_scale()
            self._rel_x = nx - int(rect.left / scale)
            self._rel_y = ny - int(rect.top  / scale)
            # Persist so position survives restarts.
            self._app.cfg["overlayRelX"] = self._rel_x
            self._app.cfg["overlayRelY"] = self._rel_y
            save_config(self._app.cfg)

    # ── LoL-style canvas button ───────────────────────────────────────────────

    _LOL_FONT = "Palatino Linotype"   # closest serif to Beaufort on Windows

    # Button themes: (outer_dark, inner_highlight, fill, text)
    _BTN_THEMES = {
        "find":     ("#463714", "#C8AA6E", "#091428", "#C8AA6E"),
        "ready":    ("#145A28", "#1EBF5A", "#091A10", "#FFFFFF"),
        "notready": ("#5A1A10", "#C83232", "#1A0808", "#E88080"),
    }
    _BTN_HOVER = {
        "find":     ("#5A4A1A", "#F0E6D3", "#091428", "#F0E6D3"),
        "ready":    ("#1A7A34", "#4AE87A", "#091A10", "#FFFFFF"),
        "notready": ("#7A2010", "#E85050", "#1A0808", "#FFFFFF"),
    }

    @staticmethod
    def _lol_pts(x0, y0, x1, y1, cut):
        return [x0+cut,y0, x1-cut,y0, x1,y0+cut, x1,y1-cut,
                x1-cut,y1, x0+cut,y1, x0,y1-cut, x0,y0+cut]

    def _set_btn(self, text: str, style: str, small: bool = False):
        # Normalise ping digits → "000ms" so width stays stable as ping fluctuates.
        stable = _re.sub(r'(\d+|---)\s*ms', '000ms', text)
        if small:
            fnt   = tkfont.Font(family=self._LOL_FONT, size=10, weight="bold")
            new_w = max(fnt.measure(stable) + 28, 68)
            new_h = 32
        else:
            fnt   = tkfont.Font(family=self._LOL_FONT, size=12, weight="bold")
            if 'ms' not in stable:
                stable += '  000ms'
            new_w = max(fnt.measure(stable) + 56, 192)
            new_h = 53

        size_changed = (int(self._btn["width"]) != new_w or
                        int(self._btn["height"]) != new_h)
        if size_changed:
            self._btn.config(width=new_w, height=new_h)

        content_changed = (text != self._btn_label or
                           style != self._btn_style or
                           small != self._btn_small)
        self._btn_label = text
        self._btn_style = style
        self._btn_small = small

        if content_changed or size_changed:
            self._draw_lol_btn()

    def _btn_set_hover(self, val: bool):
        if val == self._btn_hover:
            return
        self._btn_hover = val
        self._draw_lol_btn()

    def _draw_lol_btn(self):
        target = (self._BTN_HOVER if self._btn_hover else self._BTN_THEMES).get(
            self._btn_style, self._BTN_THEMES["find"])

        # Animate the colour sweep when toggling between the red "not ready"
        # and green "ready" states (the text/numbers update immediately).
        prev = self._btn_prev_style
        self._btn_prev_style = self._btn_style
        toggling = ({prev, self._btn_style} == {"ready", "notready"})

        if toggling and not self._btn_small and self._btn_shown is not None:
            self._animate_btn(self._btn_shown, target)
        else:
            if self._btn_anim is not None:
                self._app.after_cancel(self._btn_anim)
                self._btn_anim = None
            self._render_btn(target)

    def _animate_btn(self, c_from, c_to, steps=6):
        if self._btn_anim is not None:
            self._app.after_cancel(self._btn_anim)
            self._btn_anim = None

        def _step(i):
            t   = i / steps
            cur = tuple(_blend(c_from[k], c_to[k], t) for k in range(4))
            self._render_btn(cur)
            if i < steps:
                self._btn_anim = self._app.after(26, lambda: _step(i + 1))
            else:
                self._btn_anim = None
                self._render_btn(c_to)

        _step(1)

    def _render_btn(self, colors):
        self._btn_shown = colors
        c = self._btn
        w = int(c["width"])
        h = int(c["height"])
        b_dark, b_hi, fill, fg = colors
        cut     = 5 if self._btn_small else 9
        font_sz = 10 if self._btn_small else 12

        pts_outer  = self._lol_pts(0, 0, w, h, cut)
        pts_border = self._lol_pts(1, 1, w-1, h-1, cut-1)
        pts_inner  = self._lol_pts(2, 2, w-2, h-2, cut-2)
        cx, cy     = w // 2, h // 2 + 1

        if c.find_withtag("bg"):
            # Update existing items in-place — no blank frame between delete and redraw.
            c.coords("bg",     pts_outer)
            c.itemconfig("bg", fill=b_dark)
            c.coords("border",     pts_border)
            c.itemconfig("border", fill=b_hi)
            c.coords("fill_",     pts_inner)
            c.itemconfig("fill_", fill=fill)
            c.coords("label", cx, cy)
            c.itemconfig("label", text=self._btn_label, fill=fg,
                         font=(self._LOL_FONT, font_sz, "bold"))
        else:
            c.create_polygon(pts_outer,  fill=b_dark, outline="", tags="bg")
            c.create_polygon(pts_border, fill=b_hi,   outline="", tags="border")
            c.create_polygon(pts_inner,  fill=fill,   outline="", tags="fill_")
            c.create_text(cx, cy, text=self._btn_label, fill=fg,
                          font=(self._LOL_FONT, font_sz, "bold"),
                          anchor="center", tags="label")



# ── Build-path overlay ────────────────────────────────────────────────────────
class BuildOverlay:
    """Frameless always-on-top panel with the recommended build path for the
    champion loaded on the Builds tab — ranked or ARAM, whichever the Builds
    tab is showing (it auto-follows champ select). Toggled by a global hotkey
    (default Ctrl+Z), draggable, remembers where you left it.

    It is an ordinary topmost window, so it shows over the League client and
    over the game in Borderless / Windowed mode. Exclusive Fullscreen hides
    every overlay on Windows — nothing to be done about that here."""

    _BG, _HDR, _EDGE = "#0A1428", "#06101E", "#785A28"
    _GOLD, _TEXT, _MUTED, _FAINT, _TEAL = ("#C8AA6E", "#F0E6D2", "#A09B8C",
                                           "#5B5A56", "#0AC8B9")
    _FONT    = "Segoe UI"
    _ICON    = 30     # item icon size, px
    _WRAP    = 330    # text wrap width inside the panel, px
    _ABILITY = {"Q": "#0AC8B9", "W": "#3CBF6A", "E": "#C8AA6E", "R": "#E04040"}
    _WS_EX_NOACTIVATE = 0x08000000
    _WS_EX_TOOLWINDOW = 0x00000080

    def __init__(self, app: "App"):
        self._app     = app
        self._data    = None
        self._visible = False
        self._drag_x  = self._drag_y = 0
        self._dragged = False
        self._photos: list = []   # PhotoImage refs the labels need kept alive
        self._tip     = None

        win = tk.Toplevel(app)
        win.withdraw()
        win.overrideredirect(True)
        win.wm_attributes("-topmost", True)
        win.wm_attributes("-alpha", 0.95)
        win.configure(bg=self._EDGE)      # 1-px gold edge around the body
        self._win  = win
        self._body = tk.Frame(win, bg=self._BG)
        self._body.pack(fill="both", expand=True, padx=1, pady=1)
        self._render()

    # ── public ────────────────────────────────────────────────────────────────
    def is_visible(self) -> bool:
        return self._visible

    def toggle(self):
        if self._visible:
            self.hide()
        else:
            self.show()

    def show(self):
        self._visible = True
        self._render()
        self._place()
        self._win.deiconify()
        self._win.lift()
        self._win.wm_attributes("-topmost", True)
        self._no_activate()

    def hide(self):
        self._visible = False
        self._hide_tip()
        self._win.withdraw()

    def set_data(self, data):
        """New build data from the Builds tab (a build dict, an {'error': …}
        dict, or None)."""
        self._data = data
        if self._visible:
            self._render()
            self._place()

    def set_phase(self, phase: str):
        cfg = self._app.cfg
        if (phase == "InProgress" and cfg.get("buildOverlayAutoShow")
                and not self._visible):
            self._app._set_build_overlay_visible(True)
        elif phase in ("PreEndOfGame", "EndOfGame", "WaitingForStats") \
                and self._visible:
            self._app._set_build_overlay_visible(False)   # game over — get out of the way

    def reset_position(self):
        cfg = self._app.cfg
        cfg["buildOverlayX"] = None
        cfg["buildOverlayY"] = None
        save_config(cfg)
        if self._visible:
            self._place()

    # ── window plumbing ───────────────────────────────────────────────────────
    def _no_activate(self):
        """Never take keyboard focus: clicking or dragging the panel must not
        pull focus off the game. Applied to the Tk wrapper AND the inner window
        (Tk wraps a Toplevel; GetAncestor finds the real top-level)."""
        try:
            user32 = ctypes.windll.user32
            user32.GetAncestor.restype  = ctypes.c_void_p
            user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            inner = self._win.winfo_id()
            root  = user32.GetAncestor(inner, 2) or inner
            for hwnd in {inner, root}:
                style = user32.GetWindowLongW(hwnd, -20)
                user32.SetWindowLongW(
                    hwnd, -20,
                    style | self._WS_EX_NOACTIVATE | self._WS_EX_TOOLWINDOW)
                # NOSIZE|NOMOVE|NOZORDER|NOACTIVATE|FRAMECHANGED — commit the style
                user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0,
                                    0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
        except Exception as exc:
            _dbg(f"[build-overlay] no-activate: {exc}")

    def _place(self):
        cfg = self._app.cfg
        x, y = cfg.get("buildOverlayX"), cfg.get("buildOverlayY")
        if x is None or y is None:
            x, y = 24, 110          # top-left, clear of the in-game HUD
        self._win.update_idletasks()
        w, h = self._win.winfo_reqwidth(), self._win.winfo_reqheight()
        # Keep it on the virtual desktop: a spot saved on a monitor that is
        # gone would otherwise leave it invisible. Metrics are physical px;
        # Tk geometry is logical, hence the DPI scale.
        try:
            u  = ctypes.windll.user32
            sc = LCUOverlay._dpi_scale() or 1.0
            vx, vy = u.GetSystemMetrics(76) / sc, u.GetSystemMetrics(77) / sc
            vw, vh = u.GetSystemMetrics(78) / sc, u.GetSystemMetrics(79) / sc
            x = max(vx, min(float(x), vx + vw - w))
            y = max(vy, min(float(y), vy + vh - h))
        except Exception:
            pass
        self._win.geometry(f"+{int(x)}+{int(y)}")

    # ── drag anywhere on the panel (except the ✕) ─────────────────────────────
    def _bind_drag(self, widget):
        if getattr(widget, "_no_drag", False):
            return
        widget.bind("<ButtonPress-1>",   self._drag_start)
        widget.bind("<B1-Motion>",       self._drag_move)
        widget.bind("<ButtonRelease-1>", self._drag_end)
        for ch in widget.winfo_children():
            self._bind_drag(ch)

    def _drag_start(self, event):
        self._drag_x  = event.x_root - self._win.winfo_x()
        self._drag_y  = event.y_root - self._win.winfo_y()
        self._dragged = False

    def _drag_move(self, event):
        self._dragged = True
        self._hide_tip()
        self._win.geometry(f"+{event.x_root - self._drag_x}+{event.y_root - self._drag_y}")

    def _drag_end(self, _event):
        if not self._dragged:
            return
        cfg = self._app.cfg
        cfg["buildOverlayX"] = self._win.winfo_x()
        cfg["buildOverlayY"] = self._win.winfo_y()
        save_config(cfg)

    # ── tooltips (item names under the cursor) ────────────────────────────────
    def _tip_bind(self, widget, text):
        def _show(_e):
            self._hide_tip()
            try:
                x = widget.winfo_rootx()
                y = widget.winfo_rooty() + widget.winfo_height() + 4
                t = tk.Toplevel(widget)
                t.wm_overrideredirect(True)
                t.wm_attributes("-topmost", True)
                t.wm_geometry(f"+{x}+{y}")
                tk.Label(t, text=text, bg=TIP_BG, fg=TEXT, font=FONT_HINT,
                         padx=7, pady=4, relief="solid", borderwidth=1).pack()
                self._tip = t
            except Exception:
                pass
        widget.bind("<Enter>", _show)
        widget.bind("<Leave>", lambda _e: self._hide_tip())

    def _hide_tip(self):
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None

    # ── rendering ─────────────────────────────────────────────────────────────
    @staticmethod
    def _pairs(data, key):
        """[(item id, item name)] for a build list, ids padded with 0."""
        names = data.get(key) or []
        ids   = data.get(f"{key}_ids") or []
        return [(int(ids[i]) if i < len(ids) and ids[i] else 0, n)
                for i, n in enumerate(names)]

    def _row(self, parent, label):
        row = tk.Frame(parent, bg=self._BG)
        row.pack(fill="x", pady=2)
        tk.Label(row, text=label, bg=self._BG, fg=self._FAINT, width=7, anchor="w",
                 font=(self._FONT, 8, "bold")).pack(side="left")
        return row

    def _item_row(self, parent, label, pairs, sep=None):
        if not pairs:
            return
        row = self._row(parent, label)
        for i, (iid, name) in enumerate(pairs):
            if sep and i:
                tk.Label(row, text=sep, bg=self._BG, fg=self._FAINT,
                         font=(self._FONT, 10)).pack(side="left", padx=2)
            photo = self._app._item_photo(iid, self._ICON) if iid else None
            if photo is not None:
                self._photos.append(photo)
                lbl = tk.Label(row, image=photo, bg=self._BG, bd=0)
                lbl.pack(side="left", padx=(0, 3))
                self._tip_bind(lbl, name)
            else:
                tk.Label(row, text=name, bg=self._BG, fg=self._TEXT,
                         font=(self._FONT, 9)).pack(side="left", padx=(0, 6))

    def _render(self):
        for w in self._body.winfo_children():
            w.destroy()
        self._photos.clear()
        self._hide_tip()
        app, d, B = self._app, self._data, self._BG
        ok = bool(d) and not d.get("error")

        # ── header: champion · mode · win rate | hotkey · ✕ ──
        hdr = tk.Frame(self._body, bg=self._HDR)
        hdr.pack(fill="x")
        tk.Frame(self._body, bg=self._EDGE, height=1).pack(fill="x")
        name = str(d.get("champion", "") or "") if ok else "BUILD PATH"
        icon = None
        if ok:
            try:
                cid  = app.ddragon.find_id_fuzzy(name)
                icon = app.get_champ_icon(cid) if cid is not None else None
            except Exception:
                icon = None
        if icon is not None:
            tk.Label(hdr, image=icon, bg=self._HDR, bd=0).pack(
                side="left", padx=(10, 6), pady=6)
        else:
            dia = tk.Canvas(hdr, width=12, height=12, bg=self._HDR,
                            highlightthickness=0, bd=0)
            dia.create_polygon(6, 0, 12, 6, 6, 12, 0, 6,
                               fill=self._GOLD, outline=self._GOLD)
            dia.pack(side="left", padx=(12, 8))
        tk.Label(hdr, text=name.upper(), bg=self._HDR, fg=self._GOLD,
                 font=(self._FONT, 11, "bold")).pack(side="left", pady=8)
        if ok:
            sub = str(d.get("position", "") or "").upper().replace("_", " ")
            wr  = d.get("win_rate")
            if isinstance(wr, (int, float)):
                sub += f"  ·  {round(wr * 100)}% WR"
            tk.Label(hdr, text=sub, bg=self._HDR, fg=self._MUTED,
                     font=(self._FONT, 8)).pack(side="left", padx=(8, 0), pady=(10, 8))
        close = tk.Label(hdr, text="✕", bg=self._HDR, fg=self._MUTED,
                         font=(self._FONT, 10, "bold"), cursor="hand2", padx=8)
        close.pack(side="right", pady=6)
        close._no_drag = True
        close.bind("<Button-1>", lambda _e: app._set_build_overlay_visible(False))
        close.bind("<Enter>", lambda _e: close.config(fg=self._TEXT))
        close.bind("<Leave>", lambda _e: close.config(fg=self._MUTED))
        combo = _overlay_combo_label(app.cfg.get("buildOverlayKey") or "")
        if combo != "None":
            tk.Label(hdr, text=combo, bg=self._HDR, fg=self._FAINT,
                     font=(self._FONT, 8)).pack(side="right", padx=(0, 2))

        if not ok:
            msg = ((d or {}).get("error")
                   or "No build loaded yet.\nHover or lock a champion in champ "
                      "select, or search one on the Builds tab.")
            tk.Label(self._body, text=msg, bg=B, fg=self._MUTED,
                     font=(self._FONT, 9), justify="left",
                     wraplength=self._WRAP).pack(anchor="w", padx=14, pady=12)
            self._bind_drag(self._body)
            return

        grid = tk.Frame(self._body, bg=B)
        grid.pack(fill="x", padx=12, pady=(8, 8))

        self._item_row(grid, "START", self._pairs(d, "starter"))
        self._item_row(grid, "CORE",  self._pairs(d, "core"), sep="›")
        self._item_row(grid, "BOOTS", self._pairs(d, "boots"))
        self._item_row(grid, "LATER", self._pairs(d, "situational"))

        # ── skills: max order, then the level 1-3 opener ──
        maxo  = d.get("max_order") or []
        order = d.get("skill_order") or []
        if maxo or order:
            row = self._row(grid, "SKILLS")
            for i, a in enumerate(maxo):
                if i:
                    tk.Label(row, text="›", bg=B, fg=self._FAINT,
                             font=(self._FONT, 10)).pack(side="left", padx=3)
                tk.Label(row, text=a, bg=B, fg=self._ABILITY.get(a, self._TEXT),
                         font=(self._FONT, 12, "bold")).pack(side="left")
            if order:
                tk.Label(row, text="start " + " ".join(order[:3]), bg=B,
                         fg=self._MUTED, font=(self._FONT, 8)).pack(
                    side="left", padx=(12, 0), pady=(3, 0))

        # ── summoner spells (icons, else names) ──
        sids = d.get("spell_ids") or []
        if sids:
            row = self._row(grid, "SPELLS")
            for sid in sids[:2]:
                photo = app._spell_photo(sid, 26)
                if photo is not None:
                    self._photos.append(photo)
                    tk.Label(row, image=photo, bg=B, bd=0).pack(side="left", padx=(0, 4))
                else:
                    tk.Label(row, text=_spell_name(sid), bg=B, fg=self._TEXT,
                             font=(self._FONT, 9)).pack(side="left", padx=(0, 8))
        elif d.get("spells"):
            row = self._row(grid, "SPELLS")
            tk.Label(row, text=" + ".join(d["spells"]), bg=B, fg=self._TEXT,
                     font=(self._FONT, 9)).pack(side="left")

        # ── runes: keystone + pages, minors beneath ──
        prim  = d.get("rune_primary") or []
        pages = " + ".join(p for p in (d.get("rune_primary_page", ""),
                                       d.get("rune_secondary_page", "")) if p)
        if prim or pages:
            row = self._row(grid, "RUNES")
            if prim:
                tk.Label(row, text=prim[0], bg=B, fg=self._TEAL,
                         font=(self._FONT, 9, "bold")).pack(side="left")
            if pages:
                tk.Label(row, text=("· " if prim else "") + pages, bg=B,
                         fg=self._MUTED, font=(self._FONT, 8)).pack(
                    side="left", padx=(6, 0), pady=(1, 0))
            minors = list(prim[1:]) + list(d.get("rune_secondary") or [])
            if minors:
                tk.Label(grid, text=" · ".join(minors), bg=B, fg=self._FAINT,
                         font=(self._FONT, 8), wraplength=self._WRAP - 60,
                         justify="left").pack(anchor="w", padx=(58, 0))

        self._bind_drag(self._body)


# ── One copy at a time ─────────────────────────────────────────────────────────
# The first copy holds a named mutex for its whole life. A second launch never
# runs: it signals the first copy's "show" event (a double-click brings the
# running window up) and exits; a --startup launch exits silently (no pop-up
# while you play).
INSTANCE_MUTEX = "Global\\LOL_Client_Tool"
INSTANCE_SHOW_EVENT = "Local\\LOL_Client_Tool_show"


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype = wintypes.HANDLE
    k.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateEventW.restype = wintypes.HANDLE
    k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL,
                               wintypes.LPCWSTR]
    k.OpenEventW.restype = wintypes.HANDLE
    k.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k.SetEvent.argtypes = [wintypes.HANDLE]
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k, ctypes


def _claim_single_instance(name=INSTANCE_MUTEX):
    """Take the one-copy mutex. Returns its handle (keep it for the life of
    the process) if this is the only copy, None if another copy holds it —
    ERROR_ALREADY_EXISTS (183), or ERROR_ACCESS_DENIED (5) when the other copy
    runs as administrator and this one doesn't."""
    k, ctypes = _kernel32()
    h = k.CreateMutexW(None, False, name)
    err = ctypes.get_last_error()
    if h and err != 183:
        return h
    if h:
        k.CloseHandle(h)
    return None


def _signal_running_copy(name=INSTANCE_SHOW_EVENT):
    """Ask the running copy to show its window. True if it got the signal."""
    k, _ = _kernel32()
    h = k.OpenEventW(0x0002, False, name)          # EVENT_MODIFY_STATE
    if not h:
        return False
    try:
        return bool(k.SetEvent(h))
    finally:
        k.CloseHandle(h)


def _listen_for_show(on_show, name=INSTANCE_SHOW_EVENT, stop=None):
    """Daemon body: call on_show() each time a second launch signals. `stop`
    (a threading.Event) ends the loop — for tests."""
    k, _ = _kernel32()
    h = k.CreateEventW(None, False, False, name)   # auto-reset
    if not h:
        return
    try:
        while not (stop and stop.is_set()):
            if k.WaitForSingleObject(h, 500) == 0:
                try:
                    on_show()
                except Exception:
                    pass
    finally:
        k.CloseHandle(h)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME}   v{APP_VERSION}")
        self.configure(bg=DARK)
        self.geometry("940x690")
        self.minsize(900, 630)
        self.resizable(True, True)

        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        # Rotate (never wipe) the logs: keep the two previous sessions as
        # *.prev.log / *.prev2.log so a bug report can still be diagnosed
        # after restarts, while total size stays bounded. Tests set
        # LOLTOOL_NO_LOG_ROTATE so harness runs can't eat real evidence.
        if not os.environ.get("LOLTOOL_NO_LOG_ROTATE"):
            for _cur in (LOG_FILE, _DEBUG_LOG):
                try:
                    _cur.parent.mkdir(parents=True, exist_ok=True)
                    _p1 = _cur.with_suffix(".prev.log")
                    _p2 = _cur.with_suffix(".prev2.log")
                    if _p1.exists():
                        _p2.unlink(missing_ok=True)
                        _p1.rename(_p2)
                    if _cur.exists():
                        _cur.rename(_p1)
                    _cur.write_text("", encoding="utf-8")
                except Exception:
                    pass

        self.cfg     = load_config()
        self.ddragon = DDragon()
        self._lcu    = LCU()
        self._engine = AutoEngine(self._lcu, lambda: self.cfg, self.log,
                                  self.ddragon, self._on_phase_change,
                                  scout_bans_fn=self._scout_ban_plan)

        self._role_panels: dict = {}   # role → RolePanel
        self._connected    = False
        self._icon_images:   dict = {}   # champ id → ImageTk.PhotoImage (circular avatar)
        self._icon_pil_cache: dict = {}  # champ id → PIL.Image, awaiting main-thread materialize
        self._spell_icons:   dict = {}   # (spell id, size) → ImageTk.PhotoImage
        self._item_icons:    dict = {}   # (item id, size)  → ImageTk.PhotoImage
        self._build_data     = None      # last build dict rendered on the Builds tab
        self._opgg_stats:    dict = {}   # champ id → (season games, wins) from op.gg
        self._opgg_fetched   = False     # True once a stats fetch has succeeded
        self._opgg_fetching  = False     # a fetch worker is currently running

        # Scouting tab state
        self._scout_roster:   list = []    # [{name, tag, ally, bot, champ}] currently shown
        self._scout_cache:    dict = {}    # (name, tag) → scout result dict
        self._scout_fetching: set  = set() # (name, tag) fetches in flight
        self._scout_source    = ""         # "lobby" / "champ select" / "in game"
        self._scout_map       = 0          # map id of the lobby/game (11 = Summoner's Rift)
        self._scout_me        = None       # (name, tag) of the signed-in player
        # In game the page takes new player data only during the loading
        # screen; once the game is running it holds a snapshot (no changes
        # while he plays). Refresh shows anything that arrived late.
        self._scout_frozen    = False
        self._scout_snapshot  = None       # cache copy shown while frozen
        self._scout_saw_loading = False    # watched this game's loading screen
        # painted page (scout_paint): one picture, swapped in at once
        self._scout_canvas    = None
        self._scout_img_item  = None
        self._scout_render_job = None
        self._scout_reflow_job = None
        self._scout_wrap_w    = 0
        self._scout_paint_req = None       # (seq, page model) for the paint thread
        self._scout_paint_seq = 0
        self._scout_shown_seq = 0
        self._scout_paint_wake = threading.Event()
        self._scout_paint_thread = None
        self._scout_photo     = None
        self._scout_assets_gen = 0
        self._scout_assets    = _ScoutAssets(self.ddragon, self._scout_assets_ready)
        self._scout_banned:   list = []    # champ names already banned/locked this champ select
        self._draft_state = None             # your champ-select draft (pick suggestions)
        self._draft_data = {"meta": {}, "champ": {}, "match": {}, "dmg": {}, "syn": {}}
        self._draft_meta_at = 0.0
        self._draft_busy = False
        self._draft_again = False
        # client match history: gameId → digest inputs, kept for the whole run
        # (finished games never change, and Ranked 5s meets the same players)
        self._scout_mh_games: dict = {}    # gameId → (game, timeline)
        self._scout_mh_sem = threading.BoundedSemaphore(4)

        # Dashboard state
        self._auto_switches: dict = {}   # key → ToggleSwitch
        self._timer_widgets: dict = {}   # toggle key → (HexSlider, icon label, value label)
        self._nav_rows:      dict = {}   # page-name → (row, accent, label)
        self._nav_suffixes:  dict = {}   # page-name → badge label ("(beta)")
        self._pages:         dict = {}   # page-name → content frame

        self._build_ui()

        # System tray + start-minimised when auto-launched at Windows startup
        self._setup_tray()
        if "--startup" in sys.argv and getattr(self, "_tray", None):
            self.withdraw()   # start hidden in the tray

        # Always-on-top overlay over the League client
        self._overlay = LCUOverlay(self)

        # Build-path overlay (ranked or ARAM), toggled with the global hotkey
        self._build_overlay = BuildOverlay(self)

        # Global hotkeys: ready-up overlay toggle, build overlay toggle
        threading.Thread(target=self._watch_overlay_hotkey, daemon=True).start()

        # Local REST API for Stream Deck / external triggers
        _api_port = self.cfg.get("localApiPort", 8778)
        if _api_port:
            self.after(500, lambda: _start_local_api(self, _api_port))

        # Load champion data in background
        threading.Thread(target=self._load_champs, daemon=True).start()

        # Watch for the League client to open (auto-connect on launch)
        threading.Thread(target=self._watch_for_client, daemon=True).start()

        # Watch the ready-up relay's reachability for the header status bubble
        threading.Thread(target=self._watch_relay, daemon=True).start()

        # Live ping to the regional Riot servers, shown under the Ready Up button
        threading.Thread(target=self._watch_ping, daemon=True).start()

        # Auto-load the Builds tab for whatever champion is hovered in champ select
        threading.Thread(target=self._watch_build_hover, daemon=True).start()

        # Scouting tab: follow the lobby / game roster and fetch public stats
        threading.Thread(target=self._watch_scouting, daemon=True).start()

        # Keep League's saved shop size cleared so Item Sets aren't cut off
        threading.Thread(target=self._shop_fix_loop, daemon=True).start()
        # A second launch (double-click while this copy sits in the tray)
        # brings this window up instead of starting another copy.
        threading.Thread(
            target=_listen_for_show,
            args=(lambda: self.after(0, self._show_window),),
            daemon=True).start()

        # In game: spent gold vs lane opponents while the scoreboard key is held
        self._gold_lanes_key, self._gold_lanes = None, {}
        threading.Thread(target=self._watch_gold_diff, daemon=True).start()

        # Check for updates 3 s after startup so the UI is fully loaded first
        self.after(3000, lambda: threading.Thread(
            target=_update_check, args=(self, self.log), daemon=True,
        ).start())

    # ── Champion data ─────────────────────────────────────────────────────────
    DDRAGON_RETRY_FIRST = 15    # s before the first retry when nothing loaded
    DDRAGON_RETRY_MAX   = 120   # s cap for the backoff (and the online refresh)

    def _load_champs(self):
        """Background thread: load champion data, retrying with backoff until
        something loads. Without names, builds, runes, item sets and the
        overlay all fail ("Unknown champion: '13'")."""
        self.log("Loading champion data...")
        delay, warned = self.DDRAGON_RETRY_FIRST, False
        while True:
            n = self.ddragon.load()
            if n:
                break
            if not warned:
                warned = True
                self.log(f"Couldn't load champion data ({self.ddragon.last_error or 'no network'}) "
                         f"— retrying in the background until it works.")
            time.sleep(delay)
            delay = min(delay * 2, self.DDRAGON_RETRY_MAX)
        offline = self.ddragon.source == "cache"
        self.log(f"Loaded {n} champions"
                 + (" from the saved copy (offline) — refreshing once online." if offline else "."))
        self.after(0, self._refresh_all)
        self._prefetch_icons()   # network I/O — safe here, already off the UI thread
        self.refresh_opgg_stats()   # per-chip op.gg history (needs the client connected)
        # Started from the disk copy: keep trying the CDN quietly so a new
        # patch's champions and icon version arrive without a restart.
        while self.ddragon.source == "cache":
            time.sleep(self.DDRAGON_RETRY_MAX)
            self.ddragon.load()
            if self.ddragon.source == "network":
                self.log(f"Champion data refreshed online "
                         f"({len(self.ddragon.all_ids())} champions).")
                self.after(0, self._refresh_all)
                self._prefetch_icons()

    def get_champ_stats(self, cid):
        """op.gg season history for a champion, for the chip's right third.
        Returns (games, wins) if the summoner has played it, "nodata" if a
        fetch succeeded but this champ isn't in it, or None if not yet fetched."""
        if not self._opgg_fetched:
            return None
        return self._opgg_stats.get(int(cid), "nodata")

    def refresh_opgg_stats(self, force=False):
        """Kick off a background fetch of the signed-in summoner's per-champion
        season history from op.gg. No-op if already loaded (unless force) or a
        fetch is in flight."""
        if self._opgg_fetching:
            return
        if self._opgg_fetched and not force:
            return
        self._opgg_fetching = True
        threading.Thread(target=self._opgg_stats_worker, daemon=True).start()

    def _opgg_stats_worker(self):
        try:
            if not self.ddragon.all_ids():
                return   # champ data not loaded yet — _load_champs will retry
            summ = self._detect_summoner()
            if not summ:
                return   # client not connected yet — _on_connected will retry
            game_name, tag_line, region = summ
            stats = self._opgg_champ_stats(game_name, tag_line, region)
            if stats is None:
                return
            id_map = {}
            for name, gw in stats.items():
                cid = self.ddragon.find_id_fuzzy(name)
                if cid is not None:
                    id_map[cid] = gw
            self._opgg_stats  = id_map
            self._opgg_fetched = True
            self.after(0, self._refresh_all)
            self.log(f"op.gg history loaded for {game_name}#{tag_line} — "
                     f"{len(id_map)} champions (all queues, past 6 months).")
        except Exception as e:
            _dbg(f"[opgg] stats worker error: {e}")
        finally:
            self._opgg_fetching = False

    # ── Champion build recommendations (op.gg, diamond+) ───────────────────────
    @staticmethod
    def _dedupe(seq, cap=None):
        out = []
        for x in seq:
            if x and x not in out:
                out.append(x)
                if cap and len(out) >= cap:
                    break
        return out

    def _region_upper(self):
        try:
            r = self._lcu.get("/riotclient/region-locale")
            if r.status_code == 200:
                return str(r.json().get("webRegion", "NA")).upper()
        except Exception:
            pass
        return "NA"

    def _champ_select_pick(self):
        if not self.ddragon.all_ids():
            return None     # no names yet — the hover watcher retries each second
        return self._champ_select_pick_raw()

    def _champ_select_pick_raw(self):
        """(champion display name, op.gg position, op.gg game mode) for the
        local player's current champ-select pick/intent, or None if not in
        champ select. In ARAM (bench lobbies) the position is "" and the mode
        is "aram" — the champion in hand changes with every bench swap."""
        try:
            r = self._lcu.get("/lol-champ-select/v1/session")
            if r.status_code != 200:
                return None
            s = r.json()
            cell = s.get("localPlayerCellId")
            cid, assigned = 0, ""
            for mbr in s.get("myTeam", []):
                if mbr.get("cellId") == cell:
                    cid = int(mbr.get("championId") or 0) or \
                          int(mbr.get("championPickIntent") or 0)
                    assigned = (mbr.get("assignedPosition") or "").lower()
                    break
            if not cid:
                return None
            if s.get("benchEnabled") or self._engine.is_aram:
                return (self.ddragon.name(cid), "", "aram")
            pos = OPGG_POSITION.get(assigned, "")
            return (self.ddragon.name(cid), pos, _opgg_mode(self._engine.game_mode))
        except Exception:
            return None

    _OPGG_POS_FROM_GAME = {"top": "top", "jungle": "jungle", "middle": "mid",
                           "mid": "mid", "bottom": "adc", "utility": "support",
                           "support": "support"}

    def _ingame_pick(self):
        """(champion name, op.gg position, op.gg mode) for the local player in
        the LIVE game, from the gameflow session — the fallback when champ
        select was missed (tool started mid-game, or champion names only
        arrived after champ select). None if unknown."""
        try:
            if not self.ddragon.all_ids():
                return None
            r = self._lcu.get("/lol-gameflow/v1/session")
            if r.status_code != 200:
                return None
            gd = r.json().get("gameData") or {}
            me = self._lcu.get("/lol-summoner/v1/current-summoner")
            me = me.json() if me.status_code == 200 else {}
            puuid = str(me.get("puuid") or "")
            sid   = int(me.get("summonerId") or 0)

            def mine(e):
                return ((puuid and str(e.get("puuid") or "") == puuid)
                        or (sid and int(e.get("summonerId") or 0) == sid))

            cid, pos = 0, ""
            for e in (gd.get("teamOne") or []) + (gd.get("teamTwo") or []):
                if isinstance(e, dict) and mine(e):
                    cid = int(e.get("championId") or 0)
                    pos = str(e.get("selectedPosition") or "").lower()
                    break
            if not cid:
                for e in gd.get("playerChampionSelections") or []:
                    if isinstance(e, dict) and mine(e):
                        cid = int(e.get("championId") or 0)
                        break
            if not cid:
                return None
            name = self.ddragon.name(cid)
            if self._engine.is_aram:
                return (name, "", "aram")
            return (name, self._OPGG_POS_FROM_GAME.get(pos, ""),
                    _opgg_mode(self._engine.game_mode))
        except Exception as e:
            _dbg(f"[build] in-game pick: {e}")
            return None

    def _watch_build_hover(self):
        """Poll champ select and mirror the locally-hovered champion into the
        Builds tab — auto-pick pre-hover or a manual hover both count, replacing
        whatever was searched. Once the game is running, the live game's
        champion is used if champ select never produced a build. Runs on its
        own daemon thread."""
        last = None
        last_locked = None
        while True:
            try:
                pick = self._champ_select_pick()   # (name, pos, mode) or None
            except Exception:
                pick = None
            from_game = False
            if pick is None and getattr(self._engine, "_last_phase", "") \
                    in ("GameStart", "InProgress"):
                pick, from_game = self._ingame_pick(), True
            if pick and pick != last:
                # Carried over from champ select (same champion): keep that
                # load — it knows the assigned role, the game data often doesn't.
                if not (from_game and last and last[0] == pick[0]):
                    self.after(0, lambda p=pick: self._auto_load_build(*p))
                last = pick
            elif pick is None and last is not None:
                # Left champ select / the game — the next pick loads afresh.
                last = None
            # When our pick locks in, pop the window up on the Builds tab.
            try:
                locked = self._my_locked_champion()   # champ name or None
            except Exception:
                locked = None
            if locked and locked != last_locked:
                last_locked = locked
                self.after(0, self._restore_to_builds)
            elif locked is None:
                last_locked = None
            time.sleep(1.0)

    def _my_locked_champion(self):
        """Champion name if the local player's pick is locked in (completed), else
        None — covers both auto-lock and a manual lock."""
        try:
            r = self._lcu.get("/lol-champ-select/v1/session")
            if r.status_code != 200:
                return None
            s = r.json()
            cell = s.get("localPlayerCellId")
            for grp in s.get("actions", []):
                for a in grp:
                    if (str(a.get("actorCellId", "")) == str(cell)
                            and a.get("type") == "pick" and a.get("completed")):
                        cid = int(a.get("championId", 0) or 0)
                        if cid:
                            return self.ddragon.name(cid)
        except Exception:
            return None
        return None

    # ── Shop fix (see SHOP_SIZE_KEYS) ──────────────────────────────────────────
    def _shop_fix_loop(self):
        """Daemon: every 10 s, while the client is up and no game is running,
        clear League's saved shop size if it's back."""
        while True:
            time.sleep(10)
            try:
                self._shop_fix_once()
            except Exception as e:
                _dbg(f"[shopfix] {e}")

    def _shop_fix_once(self, now=None):
        """Remove the shop-size keys from PersistedSettings.json and game.cfg
        (fixShopItemSets) and set the shop to open on Item Sets
        (shopOpenItemSets), in one write per file. Only while the client runs (with it closed, the next login brings the
        old values back), only while no game is running (the game reads them
        at launch), and only when neither file was written in the last 5 s
        (the client may still be saving). Returns what changed, {key: old
        value} ({} if nothing)."""
        cfg = getattr(self, "cfg", None) or {}
        fix, tab = cfg.get("fixShopItemSets", True), cfg.get("shopOpenItemSets", True)
        if not (fix or tab):
            return {}
        if not getattr(self, "_connected", False):
            return {}
        if str(getattr(self._engine, "_last_phase", "") or "None") not in SHOP_FIX_PHASES:
            return {}
        root = getattr(self._lcu, "install_dir", None)
        if not root:
            return {}
        cfg_dir = Path(root) / "Config"
        persist, gamecfg = cfg_dir / "PersistedSettings.json", cfg_dir / "game.cfg"
        now = now or time.time()
        files = [p for p in (persist, gamecfg) if p.exists()]
        if not files or any(now - p.stat().st_mtime < 5 for p in files):
            return {}
        removed = {}
        if persist.exists():
            raw = persist.read_bytes()
            data = json.loads(raw.decode("utf-8-sig"))
            gone = _shop_fix_persisted(data) if fix else {}
            old_tab = _shop_tab_persisted(data) if tab else None
            if old_tab is not None:
                gone = dict(gone, CurrentTab=old_tab)
            if gone:
                nl = "\r\n" if b"\r\n" in raw else "\n"
                text = json.dumps(data, indent=4, ensure_ascii=False).replace("\n", nl)
                tmp = persist.with_suffix(".json.loltool")
                tmp.write_bytes(text.encode("utf-8"))
                os.replace(tmp, persist)
                removed.update(gone)
        if gamecfg.exists():
            text = gamecfg.read_bytes().decode("utf-8-sig")
            text, gone = _shop_fix_gamecfg(text) if fix else (text, {})
            if tab:
                text, old_tab = _shop_tab_gamecfg(text)
                if old_tab is not None:
                    gone = dict(gone, CurrentTab=old_tab)
            if gone:
                gamecfg.write_bytes(text.encode("utf-8"))
                for k, v in gone.items():
                    removed.setdefault(k, v)
        if "CurrentTab" in removed:
            _dbg(f"[shopfix] shop tab {removed['CurrentTab']!r} -> Item Sets")
        if any(k in SHOP_SIZE_KEYS for k in removed):
            scale = removed.get("ShopScale")
            self.log("Shop fix: cleared League's saved shop size"
                     + (f" (scale {scale})" if scale else "")
                     + " so the Item Sets tab isn't cut off. Turn this off in "
                       "Settings to keep a resized shop.")
        return removed

    def _restore_to_builds(self):
        """On lock-in, switch to the Builds tab. Only raise the window to the
        front when it lives on a *different* monitor than the League client /
        game — otherwise popping up would cover the game the user is watching."""
        try:
            if self._tool_on_separate_monitor():
                self.deiconify()
                self.state("normal")
                self.lift()
                self.attributes("-topmost", True)
                self.after(400, lambda: self.attributes("-topmost", False))
                self.focus_force()
        except Exception:
            pass
        try:
            self._show_page("Builds")
        except Exception:
            pass

    def _tool_on_separate_monitor(self):
        """True only when this window and the League window are on clearly
        different monitors. Conservative: any uncertainty (single monitor,
        League window not found, API failure) returns False so we never pop
        the tool over the game on the same screen."""
        try:
            import ctypes
            from ctypes import wintypes

            u = ctypes.windll.user32
            MONITOR_NEAREST = 2
            GA_ROOT = 2

            class POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            class RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                            ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

            class WINDOWPLACEMENT(ctypes.Structure):
                _fields_ = [("length", ctypes.c_uint), ("flags", ctypes.c_uint),
                            ("showCmd", ctypes.c_uint), ("ptMinPosition", POINT),
                            ("ptMaxPosition", POINT), ("rcNormalPosition", RECT)]

            u.MonitorFromWindow.restype = ctypes.c_void_p
            u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
            u.MonitorFromPoint.restype = ctypes.c_void_p
            u.MonitorFromPoint.argtypes = [POINT, wintypes.DWORD]
            u.GetAncestor.restype = wintypes.HWND
            u.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]

            # ── our own top-level; use the restored ("normal") rect so a
            #    minimized window still reports its real monitor ─────────────
            hwnd = u.GetAncestor(self.winfo_id(), GA_ROOT)
            if not hwnd:
                return False
            wp = WINDOWPLACEMENT()
            wp.length = ctypes.sizeof(wp)
            if not u.GetWindowPlacement(hwnd, ctypes.byref(wp)):
                return False
            r = wp.rcNormalPosition
            center = POINT((r.left + r.right) // 2, (r.top + r.bottom) // 2)
            tool_mon = u.MonitorFromPoint(center, MONITOR_NEAREST)

            # ── the League client / game window ───────────────────────────
            found = []

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def _cb(h, _lp):
                if not u.IsWindowVisible(h):
                    return True
                n = u.GetWindowTextLengthW(h)
                if not n:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(h, buf, n + 1)
                if "league of legends" in buf.value.lower():
                    found.append(h)
                return True

            u.EnumWindows(_cb, 0)
            if not found:
                return False   # can't locate League -> don't pop over it
            league_mon = u.MonitorFromWindow(found[0], MONITOR_NEAREST)

            return bool(tool_mon and league_mon and tool_mon != league_mon)
        except Exception:
            return False

    def _auto_load_build(self, name, pos, mode="ranked"):
        """Push a champ-select hover into the Builds tab (UI thread)."""
        if not hasattr(self, "_build_champ_var"):
            return   # Builds page hasn't been built yet
        self._build_champ_var.set(name)
        if hasattr(self, "_build_ac"):
            self._build_ac.place_forget()
        self._set_build_mode(mode)
        if pos and mode != "aram":
            self._set_build_pos(pos)
        self._load_build(name, pos or self._build_pos_var.get(), mode)

    def _fetch_build(self, champ_name, position, tier="diamond_plus", mode="ranked"):
        """Fetch a champion's diamond+ build/skill recommendations from op.gg,
        ranked (per position) or ARAM (mode="aram", no positions). Returns a
        structured dict (see _render_build) or an {'error': msg}."""
        cid = self.ddragon.find_id_fuzzy(champ_name)
        if cid is None:
            if not self.ddragon.all_ids():
                return {"error": "Champion data is still loading — the build "
                                 "will appear once it's ready."}
            return {"error": f"Unknown champion: {champ_name!r}"}
        og_name = self.ddragon.opgg_name(cid)          # UPPER_SNAKE_CASE
        mode = (mode or "ranked").lower()
        aram = (mode == "aram")
        # op.gg demands a position even for ARAM and then ignores it (verified
        # live: identical payloads for top / mid / support), so any will do.
        pos = "mid" if aram else ((position or "").lower() or "mid")
        body = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {
                "name": "lol_get_champion_analysis",
                "arguments": {
                    "champion": og_name, "position": pos,
                    "game_mode": mode, "tier": tier,
                    "desired_output_fields": [
                        "data.summary.average_stats.win_rate",
                        "data.summary.average_stats.pick_rate",
                        "data.summary.average_stats.ban_rate",
                        "data.starter_items.ids", "data.starter_items.ids_names",
                        "data.core_items.ids", "data.core_items.ids_names",
                        "data.boots.ids", "data.boots.ids_names",
                        "data.fourth_items[].ids", "data.fourth_items[].ids_names",
                        "data.fifth_items[].ids", "data.fifth_items[].ids_names",
                        "data.sixth_items[].ids", "data.sixth_items[].ids_names",
                        "data.summoner_spells.ids",
                        "data.skills.order", "data.skill_masteries.ids",
                        "data.runes.primary_page_name", "data.runes.primary_rune_names",
                        "data.runes.secondary_page_name", "data.runes.secondary_rune_names",
                        "data.damage_type",
                    ],
                },
            },
        }
        try:
            text = _opgg_post(
                body, 20, on_retry=lambda e: self.log(_opgg_retry_msg(e)))
        except Exception as e:
            _dbg(f"[build] fetch failed: {e}")
            return {"error": "Could not reach op.gg. Check your connection."}

        rec = _parse_opgg_record(text)
        if not rec or "data" not in rec:
            return {"error": "op.gg returned no build data for this pick."}
        d = rec["data"]

        def names(x):
            return x.get("ids_names", []) if isinstance(x, dict) else (x or [])

        def ids(x):
            out = []
            for i in (x.get("ids") or []) if isinstance(x, dict) else []:
                try:
                    out.append(int(i))
                except (TypeError, ValueError):
                    out.append(0)
            return out

        def top_pairs(arr, k=3):
            """[(item id, name)] — the top option of each of the first k slots."""
            out = []
            if isinstance(arr, list):
                for opt in arr:
                    nm = names(opt) if isinstance(opt, dict) else []
                    ii = ids(opt)   if isinstance(opt, dict) else []
                    if nm:
                        out.append((ii[0] if ii else 0, nm[0]))
                    if len(out) >= k:
                        break
            return out

        # Situational: the top pick of each 4th/5th/6th slot, deduped by name,
        # ids kept alongside so the overlay can draw icons.
        situ, seen = [], set()
        for iid, nm in (top_pairs(d.get("fourth_items"), 2)
                        + top_pairs(d.get("fifth_items"), 2)
                        + top_pairs(d.get("sixth_items"), 2)):
            if nm and nm not in seen:
                seen.add(nm)
                situ.append((iid, nm))
            if len(situ) >= 4:
                break

        st = (d.get("summary") or {}).get("average_stats") or {}
        spells = d.get("summoner_spells") or {}
        spell_ids = spells.get("ids") if isinstance(spells, dict) else []
        runes = d.get("runes") or {}
        starter_ids = ids(d.get("starter_items"))
        core_ids    = ids(d.get("core_items"))
        boots_ids   = ids(d.get("boots"))
        situ_ids    = [i for i, _ in situ]
        return {
            "champion":   self.ddragon.name(cid),
            "mode":       mode,
            "position":   "aram" if aram else pos,
            "win_rate":   st.get("win_rate"),
            "pick_rate":  st.get("pick_rate"),
            "ban_rate":   st.get("ban_rate"),
            "damage":     d.get("damage_type"),
            "spells":     [_spell_name(s) for s in
                           _order_spells([s for s in (spell_ids or [])
                                          if str(s).isdigit()], self.cfg)],
            "spell_ids":  _order_spells([int(s) for s in (spell_ids or [])
                                         if str(s).isdigit()], self.cfg),
            "starter":    names(d.get("starter_items")),
            "starter_ids": starter_ids,
            "core":       names(d.get("core_items")),
            "core_ids":   core_ids,
            "boots":      names(d.get("boots")),
            "boots_ids":  boots_ids,
            "situational": [n for _, n in situ],
            "situational_ids": situ_ids,
            # every item id on the page — the worker warms their icons
            "item_ids_all": [i for i in starter_ids + core_ids + boots_ids + situ_ids if i],
            "skill_order": (d.get("skills") or {}).get("order", []),
            "max_order":   (d.get("skill_masteries") or {}).get("ids", []),
            "rune_primary_page":   runes.get("primary_page_name", ""),
            "rune_primary":        runes.get("primary_rune_names", []),
            "rune_secondary_page": runes.get("secondary_page_name", ""),
            "rune_secondary":      runes.get("secondary_rune_names", []),
            # Up to 3 distinct spell + rune-page combos (most popular first),
            # each pushable to the client. op.gg exposes one per tier, so the
            # variety comes from sampling several rank tiers.
            "combos": self._fetch_combos(og_name, pos, mode),
        }

    # Rank tiers sampled for combo variety, broadest ("all") first so the most
    # popular combo is combo #1 and higher-elo variants follow.
    _COMBO_TIERS = [("all", "All ranks"), ("diamond_plus", "Diamond+"),
                    ("challenger", "Challenger")]

    def _fetch_one_combo(self, og_name, position, tier, mode="ranked"):
        """One (spells + rune page) combo for a champion/role (or ARAM) at a
        rank tier, with the IDs needed to push it to the client, or None."""
        body = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {
                "name": "lol_get_champion_analysis",
                "arguments": {
                    "champion": og_name, "position": position,
                    "game_mode": mode, "tier": tier,
                    "desired_output_fields": [
                        "data.runes.primary_page_id", "data.runes.primary_page_name",
                        "data.runes.primary_rune_ids", "data.runes.primary_rune_names",
                        "data.runes.secondary_page_id", "data.runes.secondary_page_name",
                        "data.runes.secondary_rune_ids", "data.runes.secondary_rune_names",
                        "data.runes.stat_mod_ids", "data.runes.pick_rate",
                        "data.summoner_spells.ids", "data.summoner_spells.ids_names",
                    ],
                },
            },
        }
        try:
            rec = _parse_opgg_record(_opgg_post(body, 15))
        except Exception as e:
            _dbg(f"[combo] {tier} fetch failed: {e}")
            return None
        if not rec or "data" not in rec:
            return None
        rn = (rec["data"] or {}).get("runes") or {}
        sp = (rec["data"] or {}).get("summoner_spells") or {}
        prim = [int(x) for x in (rn.get("primary_rune_ids") or [])]
        sec  = [int(x) for x in (rn.get("secondary_rune_ids") or [])]
        shard = [int(x) for x in (rn.get("stat_mod_ids") or [])]
        sids = _order_spells([int(x) for x in (sp.get("ids") or [])][:2], self.cfg)
        if not (prim and sec and len(sids) == 2):
            return None
        return {
            "primary_page_id":     int(rn.get("primary_page_id") or 0),
            "primary_page_name":   rn.get("primary_page_name", ""),
            "primary_rune_ids":    prim,
            "primary_rune_names":  rn.get("primary_rune_names", []),
            "secondary_page_id":   int(rn.get("secondary_page_id") or 0),
            "secondary_page_name": rn.get("secondary_page_name", ""),
            "secondary_rune_ids":  sec,
            "secondary_rune_names": rn.get("secondary_rune_names", []),
            "stat_mod_ids":        shard,
            "spell_ids":           sids,
            "spell_names":         [_spell_name(s) for s in sids],
            "pick_rate":           rn.get("pick_rate"),
        }

    def _fetch_combos(self, og_name, position, mode="ranked"):
        """Up to 3 DISTINCT (spells + rune page) combos, most popular first.
        Samples several rank tiers in parallel, then dedupes."""
        results = {}
        def work(tier, label):
            c = self._fetch_one_combo(og_name, position, tier, mode)
            if c:
                c["label"] = label
                results[tier] = c
        threads = [threading.Thread(target=work, args=(t, lbl), daemon=True)
                   for t, lbl in self._COMBO_TIERS]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=OPGG_RETRY_DELAY * 3 + 15)   # 2 attempts + the wait
        seen, combos = set(), []
        for tier, _label in self._COMBO_TIERS:
            c = results.get(tier)
            if not c:
                continue
            key = (c["primary_page_id"], tuple(c["primary_rune_ids"]),
                   c["secondary_page_id"], tuple(c["secondary_rune_ids"]),
                   tuple(c["stat_mod_ids"]), tuple(c["spell_ids"]))
            if key in seen:
                continue
            seen.add(key)
            combos.append(c)
            if len(combos) >= 3:
                break
        return combos

    def _detect_summoner(self):
        """(game_name, tag_line, region) for the signed-in summoner, or None."""
        lcu = self._lcu
        try:
            if not lcu._sess:
                return None
            r = lcu.get("/lol-summoner/v1/current-summoner")
            if r.status_code != 200:
                return None
            d = r.json()
            game_name = d.get("gameName") or d.get("displayName", "")
            tag_line  = d.get("tagLine", "")
            if not game_name:
                return None
            region = "na"
            try:
                rr = lcu.get("/riotclient/region-locale")
                if rr.status_code == 200:
                    region = rr.json().get("webRegion", "NA").lower()
            except Exception:
                pass
            return (game_name, tag_line, region)
        except Exception:
            return None

    def _opgg_champ_stats(self, game_name, tag_line, region):
        """All-queue (ranked AND unranked) per-champion history for the user
        over roughly the past 6 months, aggregated from op.gg match history.
        Returns {op.gg champion name: (games, wins)} or None on failure.

        NOTE: op.gg's MCP caps match history at 20 games with no pagination
        (verified — cursor/page args are ignored), so this covers up to the
        20 most recent games that fall inside the 6-month window."""
        from datetime import datetime, timezone, timedelta
        body = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {
                "name": "lol_list_summoner_matches",
                "arguments": {
                    "game_name": game_name, "tag_line": tag_line,
                    "region": region.upper(), "limit": 20,
                    "desired_output_fields": [
                        "data.game_history[].created_at",
                        "data.game_history[].game_type",
                        "data.game_history[].participants[].champion_name",
                        "data.game_history[].participants[].stats.result",
                    ],
                },
            },
        }
        try:
            text = _opgg_post(body, 20)
        except Exception as e:
            _dbg(f"[opgg] match history fetch failed: {e}")
            return None

        cutoff = datetime.now(timezone.utc) - timedelta(days=182)
        agg: dict = {}   # champ name -> [games, wins]
        # Each game: GameHistory("<created_at>","<game_type>",[Participant("<champ>",Stats("<result>"),...)],"id")
        pat = _re.compile(
            r'GameHistory\("([^"]+)","([^"]*)",\[Participant\("([^"]+)",'
            r'Stats\("([^"]*)"\)'
        )
        for mo in pat.finditer(text):
            created, _gtype, champ, result = mo.groups()
            try:
                when = datetime.fromisoformat(created)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if when < cutoff:
                    continue   # older than 6 months
            except Exception:
                pass   # unparseable date — count it rather than drop it
            res = result.upper()
            if res == "UNKNOWN":
                continue   # remake / no result — not a real game
            gw = agg.setdefault(champ, [0, 0])
            gw[0] += 1
            if res == "WIN":
                gw[1] += 1
        return {name: (g, w) for name, (g, w) in agg.items() if g > 0}

    # ── Scouting tab: Porofessor-style tags from public op.gg stats ────────────
    def _build_scouting(self, parent):
        pad = tk.Frame(parent, bg=DARK)
        pad.pack(fill="both", expand=True, padx=18, pady=(12, 6))

        hdr = tk.Frame(pad, bg=DARK)
        hdr.pack(fill="x")
        self._section_header(hdr, "Scouting Report", pady=(0, 1))
        sub = tk.Frame(pad, bg=DARK)
        sub.pack(fill="x", pady=(0, 5))
        self._scout_status_var = tk.StringVar(value=self._SCOUT_IDLE_MSG)
        tk.Label(sub, textvariable=self._scout_status_var, bg=DARK, fg=MUTED,
                 font=FONT_SMALL, anchor="w").pack(side="left")
        tk.Button(sub, text="Refresh", bg=BTN_BG, fg=GOLD, relief="flat",
                  activebackground=BTN_HOV, activeforeground=GOLD,
                  cursor="hand2", font=FONT_SMALL, padx=12, pady=0,
                  command=self._scout_force_refresh).pack(side="right")

        # The page itself: one painted picture, swapped in whole (scout_paint)
        # so updates never blink, and sized to the window — the painter shows
        # as much detail as fits, so there is nothing to scroll. (The wheel
        # still scrolls in the rare case a tiny window can't fit even the
        # smallest cards.)
        wrap = tk.Frame(pad, bg=DARK)
        wrap.pack(fill="both", expand=True)
        canvas = tk.Canvas(wrap, bg=DARK, highlightthickness=0, bd=0)
        canvas.pack(side="left", fill="both", expand=True)
        self._scout_img_item = canvas.create_image(0, 0, anchor="nw")
        canvas.bind("<Configure>", lambda e: self._scout_reflow(e.width, e.height))
        canvas.bind_all("<MouseWheel>", lambda e: (
            self._scout_leave(), canvas.yview_scroll(int(-e.delta / 120), "units"))
            if self._active_page == "Scouting" else None)
        # hovering a tag shows why the player got it
        self._scout_hits, self._scout_zoom = [], 1.0
        self._scout_tip_for = self._scout_mouse = None
        canvas.bind("<Motion>", lambda e: self._scout_hover(e.x, e.y))
        canvas.bind("<Leave>", self._scout_leave)
        # clicking a pick suggestion hovers that champion in champ select
        canvas.bind("<Button-1>", lambda e: self._scout_click(e.x, e.y))
        self._scout_cursor = ""
        self._scout_canvas = canvas
        self._render_scouting(force=True)

    def _scout_reflow(self, width, height=0):
        """Repaint (debounced) when the page changes size — cards fill the
        width and the detail level follows the height."""
        if abs(width - self._scout_wrap_w) < 6 and \
                abs(height - getattr(self, "_scout_wrap_h", 0)) < 6:
            return
        self._scout_wrap_h = height
        if self._scout_reflow_job:
            try:
                self.after_cancel(self._scout_reflow_job)
            except Exception:
                pass
        self._scout_reflow_job = self.after(
            120, lambda: (setattr(self, "_scout_reflow_job", None),
                          self._render_scouting(force=True)))

    def _scout_force_refresh(self):
        """Refetch everyone on the roster. In game (page held since the
        loading screen ended) it only shows what has arrived since."""
        if self._scout_assets is not None:
            self._scout_assets.retry()
        if self._scout_frozen:
            self._scout_snapshot = self._scout_copy_cache()
            self._render_scouting(force=True)
            return
        self._scout_cache.clear()
        for p in self._scout_roster:
            if not p.get("bot"):
                self._scout_kick_fetch(p["name"], p["tag"])
        self._render_scouting(force=True)

    # ── loading screen → hold the page for the game ──────────────────────────
    @staticmethod
    def _scout_game_loaded():
        """True once the game is past its loading screen (the in-game Live
        Client Data API reports a running clock)."""
        try:
            r = requests.get("https://127.0.0.1:2999/liveclientdata/gamestats",
                             timeout=1.5, verify=False)
            return r.status_code == 200 and \
                float((r.json() or {}).get("gameTime") or 0) > 0
        except Exception:
            return False

    def _scout_copy_cache(self):
        for _ in range(3):
            try:
                return {k: dict(v) for k, v in list(self._scout_cache.items())}
            except RuntimeError:          # a fetch thread wrote mid-copy
                continue
        return dict(self._scout_cache)

    def _scout_pending(self):
        """Players on the roster whose data hasn't fully arrived."""
        return [p for p in self._scout_roster if not p.get("bot") and (
            (p["name"], p["tag"]) not in self._scout_cache
            or self._scout_cache[(p["name"], p["tag"])].get("deep") is None)]

    def _scout_check_loading(self):
        """Watcher (in game): freeze the page when the loading screen ends.
        Started mid-game (the loading screen was missed), it waits until
        everyone's data is in, then freezes."""
        if self._scout_frozen:
            return
        if not self._scout_game_loaded():
            self._scout_saw_loading = True
            return
        if self._scout_source != "in game":
            return                          # roster not read yet
        if not self._scout_saw_loading and self._scout_pending():
            return
        self._scout_snapshot = self._scout_copy_cache()
        self._scout_frozen = True
        late = len(self._scout_pending())
        _dbg(f"[scout] loading screen over — page held for the game"
             f"{f' ({late} still loading, hidden)' if late else ''}")
        self.after(0, lambda: self._render_scouting(force=True))

    @staticmethod
    def _scout_entry_done(e):
        return bool(e) and e.get("deep") is not None and "hist" in e and "mastery" in e

    def _scout_fill_snapshot(self):
        """While the page is held for the game, a lookup that was still
        running when the loading screen ended updates its card once more
        data lands (2026-12-12: Briar's stayed 'looking them up' 32 minutes
        in). Cards that were already complete are left as they are. True
        when the held page changed."""
        snap = self._scout_snapshot
        if snap is None:
            return False
        changed = False
        for k, v in self._scout_copy_cache().items():
            old = snap.get(k)
            if not self._scout_entry_done(old) and v != old:
                snap[k] = v
                changed = True
        return changed

    def _scout_unfreeze(self):
        self._scout_frozen = False
        self._scout_snapshot = None
        self._scout_saw_loading = False
        self.after(0, lambda: self._render_scouting(force=True))

    def _scout_view_cache(self):
        if self._scout_frozen and self._scout_snapshot is not None:
            return self._scout_snapshot
        return self._scout_cache

    def _scout_map_id(self):
        """Map of the current lobby / game (11 = Summoner's Rift, 12 = ARAM)."""
        try:
            r = self._lcu.get("/lol-gameflow/v1/session")
            if r.status_code == 200:
                d = r.json() or {}
                q = (d.get("gameData") or {}).get("queue") or {}
                return int(q.get("mapId") or (d.get("map") or {}).get("id") or 0)
        except Exception:
            pass
        return 0

    # ── roster discovery ──────────────────────────────────────────────────────
    _SCOUT_IDLE_MSG = ("Waiting for a lobby — both teams are scouted whenever the "
                       "client shows them (custom games, champ select where names "
                       "aren't hidden, and always once the game starts).")

    def _watch_scouting(self):
        """Follow the lobby / champ select / live game and keep the Scouting
        roster in sync. Both teams are scouted whenever the client exposes
        them: custom lobbies list both sides, champ select carries theirTeam
        (identities present unless Riot hides them for that queue), and the
        live game always has all ten. Daemon thread."""
        last_key = None
        while True:
            if not getattr(self, "_connected", False):
                time.sleep(3.0)          # no client: nothing to ask yet
                continue
            try:
                phase = ""
                r = self._lcu.get("/lol-gameflow/v1/gameflow-phase")
                if r.status_code == 200:
                    phase = str(r.json())
                # In game, new player data lands only during the loading
                # screen; then the page holds still until the game is over.
                if phase in ("GameStart", "InProgress", "Reconnect"):
                    self._scout_check_loading()
                elif phase:
                    self._scout_saw_loading = False
                    if self._scout_frozen:
                        self._scout_unfreeze()
                if self._scout_frozen:
                    time.sleep(3.0)
                    continue
                roster, source = self._scout_roster_for_phase(phase)
                # Champions already banned or locked can't be banned any more —
                # the ban suggestions skip them, so keep that list current.
                banned = self._scout_current_bans() if phase == "ChampSelect" else []
                if banned != self._scout_banned:
                    self._scout_banned = banned
                    self.after(0, self._render_scouting)
                if roster is not None:
                    key = (source, tuple(sorted(
                        (p["name"], p["tag"], p["ally"], bool(p.get("locked")),
                         int(p.get("cid") or 0), str(p.get("pos") or ""),
                         tuple(p.get("spells") or ()))
                        for p in roster)))
                    if key != last_key:
                        last_key = key
                        if source != self._scout_source or not self._scout_me:
                            self._scout_map = self._scout_map_id()
                            summ = self._detect_summoner()
                            self._scout_me = (summ[0], summ[1]) if summ else None
                        self._scout_roster = roster
                        self._scout_source = source
                        for p in roster:
                            if not p.get("bot"):
                                self._scout_kick_fetch(p["name"], p["tag"])
                        self.after(0, self._render_scouting)
                # what you could pick, against what's on both teams
                draft = None
                if phase == "ChampSelect" and self._scout_map in (0, 11):
                    try:
                        draft = self._draft_read()
                    except Exception as e:
                        _dbg(f"[draft] read: {e}")
                if draft != self._draft_state:
                    self._draft_state = draft
                    if draft and not draft.get("locked"):
                        self._draft_kick()
                    self.after(0, self._render_scouting)
            except Exception as e:
                _dbg(f"[scout] watcher: {e}")
            time.sleep(3.0)

    def _scout_roster_for_phase(self, phase):
        """(roster, source) for the current phase, or (None, "") to keep the
        existing roster (e.g. post-game or disconnected)."""
        if phase == "Lobby":
            return self._scout_lobby_roster(), "lobby"
        if phase == "ChampSelect":
            return self._scout_champselect_roster(), "champ select"
        if phase in ("GameStart", "InProgress"):
            return self._scout_ingame_roster(), "in game"
        if phase in ("None", "Matchmaking", "ReadyCheck"):
            return None, ""      # keep whatever is displayed
        return None, ""

    def _scout_lobby_roster(self):
        """Lobby members. A custom lobby lists both sides (customTeam100 /
        customTeam200): the side holding the signed-in summoner is ours, the
        other is scouted as the enemy team."""
        out, seen = [], set()

        def add(mbr, ally):
            ident = self._scout_member_identity(mbr)
            if not ident:
                sid = int(mbr.get("summonerId", 0) or 0)
                ident = self._scout_resolve_summoner(sid) if sid else None
            if ident and ident not in seen:
                seen.add(ident)
                out.append({"name": ident[0], "tag": ident[1],
                            "ally": ally, "bot": False,
                            "pref": str(mbr.get("firstPositionPreference") or "")})

        try:
            r = self._lcu.get("/lol-lobby/v2/lobby")
            if r.status_code != 200:
                return []
            lob = r.json()
            gc  = lob.get("gameConfig") or {}
            t100 = gc.get("customTeam100") or []
            t200 = gc.get("customTeam200") or []
            if t100 or t200:
                me = self._scout_my_summoner_id()
                mine = 100 if any(int(m.get("summonerId", 0) or 0) == me
                                  for m in t100) else 200
                if not me:                    # can't tell — members[] is ours
                    mine_ids = {int(m.get("summonerId", 0) or 0)
                                for m in lob.get("members", [])}
                    mine = 100 if any(int(m.get("summonerId", 0) or 0) in mine_ids
                                      for m in t100) else 200
                for m in t100:
                    add(m, mine == 100)
                for m in t200:
                    add(m, mine == 200)
            for mbr in lob.get("members", []):
                add(mbr, True)
        except Exception as e:
            _dbg(f"[scout] lobby roster: {e}")
        return out

    def _scout_my_summoner_id(self) -> int:
        try:
            r = self._lcu.get("/lol-summoner/v1/current-summoner")
            if r.status_code == 200:
                return int(r.json().get("summonerId", 0) or 0)
        except Exception:
            pass
        return 0

    def _scout_champselect_roster(self):
        """Both teams from champ select. theirTeam is always present; its
        identities are populated unless Riot hides enemy names for the queue
        (then summonerId is 0 and there's no puuid — nothing to scout until
        the game starts). Enemy champions show once locked."""
        try:
            r = self._lcu.get("/lol-champ-select/v1/session")
            if r.status_code != 200:
                return []
            return self._scout_roster_from_session(r.json())
        except Exception as e:
            _dbg(f"[scout] champselect roster: {e}")
            return []

    def _scout_roster_from_session(self, sess: dict) -> list:
        """Roster entries from a champ-select session dict. `locked` marks a
        player whose pick is completed — they can't play anything else any
        more, so their pool no longer drives ban suggestions."""
        out = []
        locked_cells = {str(a.get("actorCellId")) for g in sess.get("actions", []) or []
                        for a in g if a.get("type") == "pick" and a.get("completed")}
        try:
            for team_key, ally in (("myTeam", True), ("theirTeam", False)):
                for mbr in sess.get(team_key, []) or []:
                    sid   = int(mbr.get("summonerId", 0) or 0)
                    puuid = str(mbr.get("puuid") or "")
                    ident = self._scout_member_identity(mbr)
                    if not ident and sid:
                        ident = self._scout_resolve_summoner(sid)
                    if not ident and puuid.strip("0-"):
                        ident = self._scout_resolve_puuid(puuid)
                    if not ident:
                        continue           # bots / hidden identities
                    # locked pick, else hover intent — for champ-scoped stats
                    cid = int(mbr.get("championId") or
                              mbr.get("championPickIntent") or 0)
                    out.append({"name": ident[0], "tag": ident[1],
                                "ally": ally, "bot": False, "cid": cid,
                                "champ": self._scout_champ_name(cid),
                                "locked": str(mbr.get("cellId")) in locked_cells,
                                "pos": str(mbr.get("assignedPosition") or ""),
                                "spells": [int(mbr.get("spell1Id") or 0),
                                           int(mbr.get("spell2Id") or 0)]})
        except Exception as e:
            _dbg(f"[scout] champselect roster: {e}")
        return out

    def _scout_ban_plan(self, session: dict):
        """Engine callback (engine thread): ban targets from the Scouting tab's
        data for this exact session. Returns (champion ids best first,
        {id: reason}, number of enemies whose stats are still loading).
        Missing enemies get their fetch kicked off here, so a fast first ban
        doesn't wait for the 3 s scouting watcher."""
        roster = self._scout_roster_from_session(session)
        pending = 0
        for p in roster:
            if p["ally"] or p.get("bot") or p.get("locked"):
                continue
            if (p["name"], p["tag"]) not in self._scout_cache:
                pending += 1
                self._scout_kick_fetch(p["name"], p["tag"])
        sugg = self._scout_ban_suggestions(roster, self._scout_cache, n=10)
        ids, why = [], {}
        for e in sugg:
            cid = self.ddragon.find_id_fuzzy(e["champ"])
            if cid is not None and cid not in why:
                ids.append(int(cid))
                why[int(cid)] = e["why"]
        return ids, why, pending

    def _scout_champ_name(self, cid):
        try:
            return self.ddragon.name(int(cid)) if cid else None
        except Exception:
            return None

    def _scout_ingame_roster(self):
        """All ten players from the live game. Ally/enemy is resolved relative
        to whichever team contains the signed-in summoner."""
        out = []
        try:
            r = self._lcu.get("/lol-gameflow/v1/session")
            if r.status_code != 200:
                return []
            gd = r.json().get("gameData", {})
            me = 0
            try:
                rr = self._lcu.get("/lol-summoner/v1/current-summoner")
                if rr.status_code == 200:
                    me = int(rr.json().get("summonerId", 0) or 0)
            except Exception:
                pass
            teams = [gd.get("teamOne", []) or [], gd.get("teamTwo", []) or []]
            # who locked what — keyed by every identity field the entries carry
            sel = {}
            for s in (gd.get("playerChampionSelections") or []):
                if not isinstance(s, dict):
                    continue
                cid = int(s.get("championId") or 0)
                if not cid:
                    continue
                spells = [int(s.get("spell1Id") or 0), int(s.get("spell2Id") or 0)]
                for k in ("summonerInternalName", "puuid", "summonerId"):
                    v = s.get(k)
                    if v:
                        sel[str(v)] = (cid, spells)
            my_team = 0
            for ti, team in enumerate(teams):
                if any(int(p.get("summonerId", 0) or 0) == me for p in team):
                    my_team = ti
                    break
            for ti, team in enumerate(teams):
                for p in team:
                    sid = int(p.get("summonerId", 0) or 0)
                    ally = (ti == my_team)
                    pos = str(p.get("selectedPosition") or "")
                    if not sid:            # bot
                        bname = p.get("botChampionName") or p.get("summonerName") \
                                or "Bot"
                        out.append({"name": str(bname), "tag": "",
                                    "ally": ally, "bot": True,
                                    "cid": int(p.get("championId") or 0), "pos": pos})
                        continue
                    ident = self._scout_member_identity(p) \
                        or self._scout_resolve_summoner(sid)
                    if ident:
                        cid, spells = next((sel[str(p[k])] for k in
                                            ("summonerInternalName", "puuid", "summonerId")
                                            if p.get(k) and str(p[k]) in sel),
                                           (int(p.get("championId") or 0), []))
                        out.append({"name": ident[0], "tag": ident[1],
                                    "ally": ally, "bot": False, "cid": cid,
                                    "champ": self._scout_champ_name(cid),
                                    "pos": pos, "spells": spells})
        except Exception as e:
            _dbg(f"[scout] ingame roster: {e}")
        return out

    @staticmethod
    def _scout_member_identity(mbr):
        """(gameName, tagLine) from a lobby/gameData member dict, if present."""
        g = mbr.get("gameName") or ""
        t = mbr.get("tagLine") or ""
        if g:
            return (str(g), str(t))
        rid = mbr.get("riotId") or ""
        if rid and "#" in rid:
            g, _, t = rid.partition("#")
            return (g, t)
        return None

    def _scout_resolve_summoner(self, sid):
        try:
            r = self._lcu.get(f"/lol-summoner/v1/summoners/{sid}")
            if r.status_code == 200:
                d = r.json()
                g = d.get("gameName") or d.get("displayName") or ""
                if g:
                    return (str(g), str(d.get("tagLine", "") or ""))
        except Exception:
            pass
        return None

    def _scout_resolve_puuid(self, puuid):
        """(gameName, tagLine) for a puuid — champ-select theirTeam entries
        sometimes carry only the puuid."""
        try:
            r = self._lcu.get(f"/lol-summoner/v2/summoners/puuid/{puuid}")
            if r.status_code == 200:
                d = r.json()
                g = d.get("gameName") or d.get("displayName") or ""
                if g:
                    return (str(g), str(d.get("tagLine", "") or ""))
        except Exception:
            pass
        return None

    # ── per-player fetch (op.gg public data) ──────────────────────────────────
    def _scout_kick_fetch(self, name, tag):
        key = (name, tag)
        if key in self._scout_cache or key in self._scout_fetching:
            return
        self._scout_fetching.add(key)
        threading.Thread(target=self._scout_fetch_worker, args=(name, tag),
                         daemon=True).start()

    def _scout_fetch_worker(self, name, tag):
        key = (name, tag)
        try:
            # 1. op.gg (rank, season pool) — shown as soon as it lands.
            # Tags are computed at render time (they depend on the champion
            # the player is currently locked onto, which changes without a
            # refetch) — the cache only holds the raw data.
            entry = {"prof": {}, "games": [], "ok": False, "deep": None}
            try:
                region = "na"
                summ = self._detect_summoner()
                if summ:
                    region = summ[2]
                prof  = self._scout_profile(name, tag, region)
                games = self._scout_matches(name, tag, region)
                entry.update(prof=prof or {}, games=games or [],
                             ok=prof is not None)
            except Exception as e:
                _dbg(f"[scout] fetch {name}#{tag}: {e}")
            self._scout_cache[key] = entry
            self.after(0, self._render_scouting)
            # 2. the slower, richer pass: game timelines from the League
            # client — early deaths, lane diffs, throws (runs even when
            # op.gg failed)
            try:
                entry["deep"] = self._scout_deep_fetch(name, tag, entry)
            except Exception as e:
                entry["deep"] = []
                _dbg(f"[scout] client history {name}#{tag}: {e}")
            if entry["deep"]:
                entry["ok"] = True
        finally:
            self._scout_fetching.discard(key)
            self.after(0, self._render_scouting)

    def _scout_mh_get(self, ep, timeout=20, params=None):
        lcu = self._lcu
        if lcu is None:
            return None
        with self._scout_mh_sem:          # ≤ 4 history calls at once
            r = lcu.get(ep, timeout=timeout, params=params)
        return r.json() if r.status_code == 200 else None

    def _scout_deep_fetch(self, name, tag, entry=None):
        """Digests of this player's last SCOUT_MH_GAMES Summoner's Rift games,
        read from the League client (see _mh_digest). [] when the client is
        closed or the player can't be found. With the cache `entry`, also
        fills its champion mastery and the light records of up to
        SCOUT_HIST_SCAN recent games ("mastery", "hist")."""
        if self._lcu is None:
            return []
        who = self._scout_mh_get("/lol-summoner/v1/alias/lookup", 10,
                                 {"gameName": name, "tagLine": tag})
        puuid = (who or {}).get("puuid")
        if not puuid:
            return []
        if entry is not None:
            try:
                ms = self._scout_mh_get(
                    f"/lol-champion-mastery/v1/{puuid}/champion-mastery", 10)
                if isinstance(ms, list):
                    entry["mastery"] = _scout_mastery_map(ms)
                    self.after(0, self._render_scouting)
            except Exception as e:
                _dbg(f"[scout] mastery {name}#{tag}: {e}")
        # The client keeps ONE match list per player, whatever range is asked
        # for: read 100 games first (the champion record), since asking for 40
        # first would pin it at 40. 100 sometimes fails (HTTP 500) where 40
        # works, so fall back to 40 (2026-12-12).
        raw = []
        for n in (SCOUT_HIST_SCAN, SCOUT_MH_SCAN):
            try:
                lst = self._scout_mh_get(
                    f"/lol-match-history/v1/products/lol/{puuid}/matches"
                    f"?begIndex=0&endIndex={n - 1}", 45) or {}
            except Exception as e:
                _dbg(f"[scout] match list {name}#{tag} ({n}): {e}")
                lst = {}
            raw = (lst.get("games") or {}).get("games") or []
            if raw:
                break
        if entry is not None:
            entry["hist"] = [h for h in map(_mh_light, raw) if h]
            self.after(0, self._render_scouting)
        games = [g for g in raw if _mh_scoutable(g)][:SCOUT_MH_GAMES]
        out = []
        for g in games:
            gid = g.get("gameId")
            pair = self._scout_mh_games.get(gid)
            if pair is None:
                full = self._scout_mh_get(f"/lol-match-history/v1/games/{gid}")
                tl = self._scout_mh_get(
                    f"/lol-match-history/v1/game-timelines/{gid}", 30)
                if not full:
                    continue
                pair = (full, tl or {})
                if len(self._scout_mh_games) > 150:
                    self._scout_mh_games.clear()
                self._scout_mh_games[gid] = pair
            d = _mh_digest(pair[0], pair[1], puuid)
            if d:
                out.append(d)
        _dbg(f"[scout] client history {name}#{tag}: {len(out)} games")
        return out

    @staticmethod
    def _opgg_mcp(tool, args, timeout=25):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": args}}
        return _opgg_post(body, timeout)

    def _scout_profile(self, name, tag, region):
        """Normalized public profile: level, best ranked queue (tier/lp/W-L +
        op.gg's streak/veteran/inactive flags) and last-season tier. None on
        total failure, {} for a valid account with no ranked data."""
        try:
            text = self._opgg_mcp("lol_get_summoner_profile",
                                  {"game_name": name, "tag_line": tag,
                                   "region": region.upper()})
            rec = _parse_opgg_record(text)
            summ = (rec or {}).get("data", {}).get("summoner")
            if not isinstance(summ, dict):
                return None
            out = {"level": int(summ.get("level") or 0)}
            for ls in (summ.get("league_stats") or []):
                if not isinstance(ls, dict):
                    continue
                qt = str(ls.get("game_type", ""))
                ti = ls.get("tier_info") or {}
                tier = (ti.get("tier") if isinstance(ti, dict) else None)
                if tier and "queue" not in out:
                    out.update({
                        "queue":  "Solo" if qt == "SOLORANKED" else
                                  ("Flex" if qt == "FLEXRANKED" else qt.title()),
                        "tier":   str(tier),
                        "division": ti.get("division"),
                        "lp":     ti.get("lp"),
                        "wins":   int(ls.get("win") or 0),
                        "losses": int(ls.get("lose") or 0),
                        "hot_streak":  bool(ls.get("is_hot_streak")),
                        "fresh_blood": bool(ls.get("is_fresh_blood")),
                        "veteran":     bool(ls.get("is_veteran")),
                        "inactive":    bool(ls.get("is_inactive")),
                    })
            # last season's tier (for "unranked but was X" flavour)
            try:
                prev = summ.get("previous_season_tiers") or []
                for pst in reversed(prev):
                    for re_ in (pst.get("rank_entries") or []):
                        ri = re_.get("rank_info")
                        if isinstance(ri, dict) and ri.get("tier"):
                            out.setdefault("prev_tier", str(ri["tier"]))
            except Exception:
                pass
            # season champion pool (most_champions.champion_stats)
            try:
                mc = summ.get("most_champions")
                blocks = mc if isinstance(mc, list) else \
                         ([mc] if isinstance(mc, dict) else [])
                stats = None
                for b in blocks:
                    if isinstance(b, dict) and isinstance(b.get("champion_stats"), list):
                        if stats is None or "RANKED" in str(b.get("game_type", "")).upper():
                            stats = b["champion_stats"]
                pool, pentas = [], 0
                for cs_ in (stats or []):
                    if not isinstance(cs_, dict):
                        continue
                    play = int(cs_.get("play") or 0)
                    if play <= 0:
                        continue
                    nm = None
                    for v in cs_.values():   # champion display name rides along
                        if isinstance(v, str) and v and not v.startswith("http"):
                            nm = v
                    pool.append({"id": int(cs_.get("id") or 0), "name": nm,
                                 "play": play, "win": int(cs_.get("win") or 0),
                                 "lose": int(cs_.get("lose") or 0)})
                    pentas += int(cs_.get("penta_kill") or 0)
                pool.sort(key=lambda c: -c["play"])
                if pool:
                    out["pool"] = pool[:6]
                    out["pool_all"] = pool
                    out["pool_games"] = sum(c["play"] for c in pool)
                if pentas:
                    out["pentas"] = pentas
            except Exception:
                pass
            return out
        except Exception as e:
            _dbg(f"[scout] profile {name}#{tag}: {e}")
            return None

    def _scout_matches(self, name, tag, region):
        """Up to 20 recent games: [{when, champ, pos, result, k, d, a}]."""
        try:
            text = self._opgg_mcp("lol_list_summoner_matches", {
                "game_name": name, "tag_line": tag, "region": region.upper(),
                "limit": 20,
                "desired_output_fields": [
                    "data.game_history[].id",
                    "data.game_history[].created_at",
                    "data.game_history[].game_type",
                    "data.game_history[].game_length_second",
                    "data.game_history[].participants[].champion_name",
                    "data.game_history[].participants[].position",
                    "data.game_history[].participants[].stats.result",
                    "data.game_history[].participants[].stats.kill",
                    "data.game_history[].participants[].stats.death",
                    "data.game_history[].participants[].stats.assist",
                    "data.game_history[].participants[].stats.minion_kill",
                    "data.game_history[].participants[].stats.neutral_minion_kill",
                    "data.game_history[].participants[].stats.vision_wards_bought_in_game",
                    "data.game_history[].participants[].stats.largest_multi_kill",
                    "data.game_history[].participants[].stats.total_damage_dealt_to_champions",
                ]})
            rec = _parse_opgg_record(text)
            hist = (rec or {}).get("data", {}).get("game_history") or []
            out = []
            for g in hist:
                if not isinstance(g, dict):
                    continue
                parts = g.get("participants") or []
                p = parts[0] if parts and isinstance(parts[0], dict) else {}
                st = p.get("stats") or {}
                res = str(st.get("result", "") or "").upper()
                if res == "UNKNOWN":
                    continue               # remake
                out.append({
                    "gid":    str(g.get("id", "") or ""),
                    "when":   str(g.get("created_at", "") or ""),
                    "qtype":  str(g.get("game_type", "") or "").upper(),
                    "dur":    int(g.get("game_length_second") or 0),
                    "champ":  str(p.get("champion_name", "") or ""),
                    "pos":    str(p.get("position", "") or ""),
                    "result": res,
                    "k": int(st.get("kill") or 0),
                    "d": int(st.get("death") or 0),
                    "a": int(st.get("assist") or 0),
                    # lane minions + jungle camps — minion_kill alone made
                    # every jungler read "allergic to minions" (2026-12-05)
                    "cs":    int(st.get("minion_kill") or 0)
                             + int(st.get("neutral_minion_kill") or 0),
                    "pinks": int(st.get("vision_wards_bought_in_game") or 0),
                    "multi": int(st.get("largest_multi_kill") or 0),
                    "dmg":   int(st.get("total_damage_dealt_to_champions") or 0),
                })
            return out
        except Exception as e:
            _dbg(f"[scout] matches {name}#{tag}: {e}")
            return None

    # ── the tag engine ────────────────────────────────────────────────────────
    @staticmethod
    def _scout_tags(prof, games, champ=None, deep=False):
        """Porofessor-style tags: [(text, color)]. Pure function of the
        normalized profile + match list so it's easy to test. Every tag type
        carries its own unique leading glyph (rendered as a chip icon).
        `champ` = the champion this player is locked onto right now; CS stats
        are only produced for games on that champion."""
        from datetime import datetime, timezone, timedelta
        tags = []
        prof  = prof or {}
        games = list(games or [])

        # ── profile-driven ──
        wins, losses = int(prof.get("wins") or 0), int(prof.get("losses") or 0)
        total = wins + losses
        if prof.get("hot_streak"):
            tags.append((_why("🔥 Ranked hot streak", "Riot marks them as on a ranked hot streak (several wins in a row)."), GREEN))
        if prof.get("inactive"):
            tags.append((_why("💤 Rank decay — been away", "Riot marks their rank as decaying: they haven't played ranked in a while."), MUTED))
        if prof.get("veteran"):
            tags.append((_why("🎖 Veteran at this rank", "Riot marks them as a veteran: 100+ games at this rank."), TEAL))
        elif prof.get("fresh_blood"):
            tags.append((_why("🩸 New to this rank", "Riot marks them as new to this rank: they only just got here."), TEAL))
        if total >= 10:
            wr = wins / total
            if wr >= 0.60:
                tags.append((_why(f"😈 {wr:.0%} ranked WR — smurf energy", f"{wins} wins, {losses} losses in ranked this season. Shown at 60%+ over 10+ games."), GOLD))
            elif wr <= 0.45:
                tags.append((_why(f"📉 {wr:.0%} ranked WR", f"{wins} wins, {losses} losses in ranked this season. Shown at 45% or less over 10+ games."), RED))
        lvl = int(prof.get("level") or 0)
        if 0 < lvl < 60:
            tags.append((_why(f"🌱 Level {lvl} account", "Account level below 60: a new or rarely played account."), GOLD))
        if not prof.get("tier") and prof.get("prev_tier"):
            tags.append((_why(f"🏅 Last season {str(prof['prev_tier']).title()}", f"Unranked this season; they finished last season in {str(prof['prev_tier']).title()}."), TEAL))
        # season-long champion habits (most_champions pool)
        pool = prof.get("pool") or []
        pg   = int(prof.get("pool_games") or 0)
        if pool and pg >= 20:
            top = pool[0]
            share = top["play"] / max(1, pg)
            if share >= 0.4:
                nm = top.get("name") or f"#{top.get('id')}"
                tags.append((_why(f"🎯 Season one-trick: {nm} ({top['play']} games)", f"{top['play']} of their {pg} ranked games this season were on {nm} ({share:.0%})."), GOLD))
        if int(prof.get("pentas") or 0) >= 1:
            n = int(prof["pentas"])
            tags.append((_why(f"☠️ {n} penta{'s' if n > 1 else ''} this season", f"{n} pentakill{'s' if n > 1 else ''} in ranked this season (op.gg)."), GOLD))

        # ── match-history-driven (newest first) ──
        def _ts(g):
            try:
                d = datetime.fromisoformat(g["when"])
                return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
            except Exception:
                return datetime.now(timezone.utc)
        games.sort(key=_ts, reverse=True)

        if games:
            # current streak
            streak, res0 = 0, games[0]["result"]
            for g in games:
                if g["result"] == res0:
                    streak += 1
                else:
                    break
            if streak >= 3:
                tags.append((_why(f"🚀 Won last {streak}", f"Their last {streak} games were all wins."), GREEN) if res0 == "WIN"
                            else (_why(f"🧊 Lost last {streak} — tilted?", f"Their last {streak} games were all losses."), RED))
            # farming: cs per minute on real (timed) SR games — shown ONLY for
            # the champion this player is locked onto right now, so a support
            # main's fill games can't smear their carry pick (and vice versa).
            # High on the list: it's intel about the champion in THIS game.
            timed = [g for g in games if g.get("dur", 0) >= 600
                     and "ARAM" not in g.get("qtype", "")]
            if champ:
                norm = lambda s: _re.sub(r"[^a-z0-9]", "", str(s).lower())
                on_champ = [g for g in timed if norm(g.get("champ")) == norm(champ)]
                if len(on_champ) >= 3:
                    cspm = sum(g.get("cs", 0) for g in on_champ) / \
                           max(1.0, sum(g["dur"] for g in on_champ) / 60.0)
                    as_supp = sum(1 for g in on_champ
                                  if g.get("pos") == "SUPPORT") \
                        >= len(on_champ) / 2
                    if cspm >= 8.0:
                        tags.append((_why(f"🌾 {cspm:.1f} CS/min on {champ}"
                                          " — farming machine",
                                          f"{cspm:.1f} CS per minute over their last "
                                          f"{len(on_champ)} games on {champ}. Shown at 8+."),
                                     GOLD))
                    elif cspm <= 4.5 and not as_supp:
                        tags.append((_why(f"🐟 {cspm:.1f} CS/min on {champ}"
                                          " — allergic to minions",
                                          f"{cspm:.1f} CS per minute over their last "
                                          f"{len(on_champ)} games on {champ}. Shown at 4.5 or "
                                          f"less."), RED))
            # KDA
            k = sum(g["k"] for g in games)
            d = sum(g["d"] for g in games)
            a = sum(g["a"] for g in games)
            kda = (k + a) / max(1, d)
            if deep:
                pass                         # the KDA tile covers it
            elif kda >= 4.0:
                tags.append((_why(f"🧮 {kda:.1f} KDA — plays it clean", f"KDA {kda:.1f} over their last {len(games)} games ({k}/{d}/{a})."), TEAL))
            elif kda < 1.5:
                tags.append((_why(f"⚔️ {kda:.1f} KDA — fights everything", f"KDA {kda:.1f} over their last {len(games)} games ({k}/{d}/{a})."), RED))
            # champion habits
            by_champ: dict = {}
            for g in games:
                if g["champ"]:
                    by_champ[g["champ"]] = by_champ.get(g["champ"], 0) + 1
            if by_champ:
                top, cnt = max(by_champ.items(), key=lambda kv: kv[1])
                if len(games) >= 6 and cnt / len(games) >= 0.5:
                    tags.append((_why(f"🔂 One-trick: {top}", f"{cnt} of their last {len(games)} games were on {top}."), GOLD))
                elif len(by_champ) >= 8:
                    tags.append((_why("🃏 Champion roulette — plays anything", f"{len(by_champ)} different champions in their last {len(games)} games."), TEAL))
            # play volume
            now = datetime.now(timezone.utc)
            week = sum(1 for g in games if now - _ts(g) <= timedelta(days=7))
            if week >= 15:
                tags.append((_why(f"🎮 {week}+ games this week", f"{week} games in the last 7 days."), TEAL))
            elif now - _ts(games[0]) >= timedelta(days=14):
                days = (now - _ts(games[0])).days
                tags.append((_why(f"🕸 Rusty — first game in {days} days", f"Their most recent game was {days} days ago."), MUTED))
            # main position / autofill magnet
            by_pos: dict = {}
            for g in games:
                if g["pos"]:
                    by_pos[g["pos"]] = by_pos.get(g["pos"], 0) + 1
            if by_pos:
                pos, cnt = max(by_pos.items(), key=lambda kv: kv[1])
                if cnt / len(games) >= 0.6:
                    tags.append((_why(f"🧭 {pos.upper()} main", f"{cnt} of their last {len(games)} games were {pos.lower()}."), MUTED))
                elif len(by_pos) >= 4:
                    tags.append((_why("🎭 Autofill magnet — plays every role", f"Played {len(by_pos)} different roles in their last {len(games)} games."), TEAL))

            # ── unusual patterns ──
            main_pos = max(by_pos.items(), key=lambda kv: kv[1])[0] \
                if by_pos else ""
            # queue mix: draft player who actually lives in ARAM
            aram = sum(1 for g in games if "ARAM" in g.get("qtype", ""))
            if len(games) >= 8 and aram / len(games) >= 0.5:
                tags.append((_why(f"🎲 {aram}/{len(games)} recent games are ARAM", f"{aram} of their last {len(games)} games were ARAM."), TEAL))
            # vision habits (control wards)
            if len(timed) >= 5:
                avg_pinks = sum(g.get("pinks", 0) for g in timed) / len(timed)
                if avg_pinks < 0.4:
                    tags.append((_why("🙈 Never buys control wards", f"{avg_pinks:.1f} control wards bought per game over {len(timed)} games."), RED))
                elif avg_pinks >= 2.5:
                    tags.append((_why(f"👁 {avg_pinks:.1f} control wards/game", f"{avg_pinks:.1f} control wards bought per game over {len(timed)} games."), GREEN))
            # damage output per minute
            if len(timed) >= 5 and main_pos != "SUPPORT" and not deep:
                dpm = sum(g.get("dmg", 0) for g in timed) / \
                      max(1.0, sum(g["dur"] for g in timed) / 60.0)
                if dpm >= 900:
                    tags.append((_why(f"💥 {dpm:,.0f} damage/min", f"{dpm:,.0f} damage to champions per minute over {len(timed)} games."), GOLD))
                elif dpm <= 350:
                    tags.append((_why("🕊 Pacifist — damage MIA", f"Only {dpm:,.0f} damage to champions per minute over {len(timed)} games."), RED))
            # a recent quadra / penta
            best_multi = max((g.get("multi", 0) for g in games), default=0)
            if best_multi >= 5:
                tags.append((_why("💀 Penta in recent games", f"A pentakill in one of their last {len(games)} games."), GOLD))
            elif best_multi == 4:
                tags.append((_why("🔪 Quadra in recent games", f"A quadra kill in one of their last {len(games)} games."), TEAL))
            # binge sessions: consecutive games queued back-to-back
            times = sorted((_ts(g), g.get("dur", 0)) for g in games)
            chain = best_chain = 1
            for (t0, d0), (t1, _d1) in zip(times, times[1:]):
                gap = (t1 - t0).total_seconds() - d0
                chain = chain + 1 if gap <= 1800 else 1
                best_chain = max(best_chain, chain)
            if best_chain >= 5:
                tags.append((_why(f"🎢 {best_chain} games back-to-back — binge queuer", f"Played {best_chain} games in a row with under 30 minutes between them."), TEAL))
            # night owl: most games start late at night (local time)
            late = sum(1 for g in games
                       if _ts(g).astimezone().hour >= 22 or
                          _ts(g).astimezone().hour < 5)
            if len(games) >= 8 and late / len(games) >= 0.5:
                tags.append((_why("🌙 Night owl — queues after 10pm", f"{late} of their last {len(games)} games started between 10pm and 5am (your time)."), MUTED))
        elif not prof.get("tier") and not deep:
            tags.append((_why("👻 No public history", "op.gg has no rank and no recent games for them."), MUTED))
        return tags

    def _scout_current_bans(self) -> list:
        """Champion names already banned, or locked by either team, in the
        current champ select — nothing on this list can still be banned."""
        out = []
        try:
            r = self._lcu.get("/lol-champ-select/v1/session")
            if r.status_code != 200:
                return []
            sess = r.json()
            ids = set()
            for k in ("myTeamBans", "theirTeamBans"):
                for cid in (sess.get("bans") or {}).get(k, []) or []:
                    if int(cid or 0):
                        ids.add(int(cid))
            for k in ("myTeam", "theirTeam"):
                for mbr in sess.get(k, []) or []:
                    cid = int(mbr.get("championId") or 0)
                    if cid:
                        ids.add(cid)
            for grp in sess.get("actions", []) or []:
                for a in grp:
                    if a.get("completed") and a.get("type") in ("ban", "pick"):
                        cid = int(a.get("championId") or 0)
                        if cid:
                            ids.add(cid)
            out = sorted(self.ddragon.name(c) for c in ids)
        except Exception as e:
            _dbg(f"[scout] current bans: {e}")
        return out

    # Queues whose games say nothing about a draft pick.
    _SCOUT_OFF_MAP = ("ARAM", "URF", "ARENA", "NEXUS", "TUTORIAL")

    @staticmethod
    def _scout_ban_suggestions(roster, cache, n=5, exclude=()):
        """Top-n champions to ban against the scouted ENEMY players, weighted
        toward banning out narrow pools. Pure function of the roster + cache.

        Per enemy, each champion's share of their games is built from the
        season pool (ranked-preferred top champions) and their recent
        Summoner's Rift games, weighted by sample size. A player's pool
        concentration H = Σ share² (1 = pure one-trick, ~0.1 = plays
        anything). Then

            score(champ, player) = share · (0.4 + H) · confidence · (0.5 + WR)

        so the same share counts about 2.7× more against a one-trick than
        against a champion-roulette player, a champion they actually win on
        counts more, and thin samples (confidence = min(1, games/6)) count
        less. Scores add across enemies who share a champion. Champions in
        `exclude` (already banned / locked) are skipped.

        Returns [{champ, score, players: [{name, games, total, wr, share,
        narrow}], why}] best first; [] when no enemy data is cached."""
        norm = lambda x: _re.sub(r"[^a-z0-9]", "", str(x or "").lower())
        skip = {norm(x) for x in exclude}
        agg: dict = {}        # norm champ → {"champ", "score", "players"}
        for p in roster or []:
            if p.get("ally") or p.get("bot") or p.get("locked"):
                continue      # a locked enemy can't play anything else now
            data = (cache or {}).get((p["name"], p["tag"])) or {}
            prof  = data.get("prof") or {}
            games = [g for g in (data.get("games") or [])
                     if g.get("champ") and not any(
                         t in str(g.get("qtype", "")).upper()
                         for t in App._SCOUT_OFF_MAP)]
            stats: dict = {}   # norm champ → [games, wins, display name]
            for c in prof.get("pool") or []:
                nm = c.get("name") or ""
                if not nm:
                    continue
                st = stats.setdefault(norm(nm), [0, 0, nm])
                st[0] += int(c.get("play") or 0)
                st[1] += int(c.get("win") or 0)
            for g in games:
                st = stats.setdefault(norm(g["champ"]), [0, 0, g["champ"]])
                st[0] += 1
                st[1] += 1 if g.get("result") == "WIN" else 0
            total = int(prof.get("pool_games") or 0) + len(games)
            if total <= 0 or not stats:
                continue
            shares = {k: v[0] / total for k, v in stats.items()}
            H = sum(sh * sh for sh in shares.values())
            for k, (gc, wc, nm) in stats.items():
                if k in skip or gc <= 0:
                    continue
                share = shares[k]
                wr    = (wc + 2) / (gc + 4)              # smoothed toward 50 %
                conf  = min(1.0, gc / 6.0)
                sc    = share * (0.4 + H) * conf * (0.5 + wr)
                if sc <= 0:
                    continue
                ent = agg.setdefault(k, {"champ": nm, "score": 0.0, "players": []})
                ent["score"] += sc
                ent["players"].append({
                    "name": p["name"], "games": gc, "total": total,
                    "wr": wc / gc if gc else 0.0, "share": share,
                    "narrow": H >= 0.3 or share >= 0.4,
                })
        out = sorted(agg.values(), key=lambda e: -e["score"])[:n]
        for e in out:
            bits = []
            for pl in sorted(e["players"], key=lambda x: -x["share"]):
                tag = ("one-trick" if pl["share"] >= 0.4 else
                       "narrow pool" if pl["narrow"] else "")
                bits.append(f"{pl['name']}: {pl['games']} of {pl['total']} games, "
                            f"{pl['wr']:.0%} WR" + (f" · {tag}" if tag else ""))
            e["why"] = "   |   ".join(bits)
        return out

    @staticmethod
    def _scout_duo_tags(roster, cache):
        """Cross-player pattern: shared recent game ids = premade. Returns
        {(name, tag): [(tag_text, color), ...]} — enemy premades included,
        that's exactly the intel you want."""
        ids = {}
        for p in roster:
            if p.get("bot"):
                continue
            data = cache.get((p["name"], p["tag"]))
            if not data:
                continue
            gids = {g["gid"] for g in data.get("games", []) if g.get("gid")}
            if gids:
                ids[(p["name"], p["tag"])] = gids
        out: dict = {}
        keys = list(ids)
        for i, ka in enumerate(keys):
            for kb in keys[i + 1:]:
                shared = len(ids[ka] & ids[kb])
                if shared >= 3:
                    out.setdefault(ka, []).append(
                        (_why(f"🤝 Duo with {kb[0]} ({shared} games)", f"{kb[0]} was in {shared} of the same recent games: they queue together."), MUTED))
                    out.setdefault(kb, []).append(
                        (_why(f"🤝 Duo with {ka[0]} ({shared} games)", f"{ka[0]} was in {shared} of the same recent games: they queue together."), MUTED))
        return out

    # ── rendering: the page is painted (scout_paint) and swapped in whole ─────
    def _render_scouting(self, force=False):
        """Ask for a repaint. Cheap and safe to call often: calls within
        80 ms merge, painting runs on its own thread, and the new picture
        replaces the old one in one step, so nothing blinks. While the page
        is held for a running game only `force` (resize, Refresh) repaints."""
        if self._scout_canvas is None:
            return
        if self._scout_frozen and not force and not self._scout_fill_snapshot():
            return
        if self._scout_render_job:
            return
        self._scout_render_job = self.after(80, self._scout_paint_kick)

    def _scout_paint_kick(self):
        self._scout_render_job = None
        try:
            model = self._scout_page_model()
        except Exception as e:
            _dbg(f"[scout] page model: {e}")
            return
        self._scout_paint_seq += 1
        self._scout_paint_req = (self._scout_paint_seq, model)
        t = self._scout_paint_thread
        if t is None or not t.is_alive():
            self._scout_paint_thread = threading.Thread(
                target=self._scout_paint_loop, daemon=True)
            self._scout_paint_thread.start()
        self._scout_paint_wake.set()

    def _scout_paint_loop(self):
        """Paint thread: always paints the newest request only."""
        from scout_paint import ScoutPainter
        painter = ScoutPainter(self._scout_assets)
        gen = None
        while True:
            self._scout_paint_wake.wait()
            self._scout_paint_wake.clear()
            req, self._scout_paint_req = self._scout_paint_req, None
            if not req:
                continue
            seq, model = req
            if model.get("assets_gen") != gen:     # new pictures downloaded
                gen = model.get("assets_gen")
                painter.forget_images()
            try:
                img = painter.page(model)
                hits = list(painter.hits)
                zoom = painter.s / max(0.5, float(model.get("scale") or 1.0))
            except Exception as e:
                _dbg(f"[scout] paint: {type(e).__name__}: {e}")
                continue
            try:
                self.after(0, lambda s=seq, i=img, h=hits, z=zoom: self._scout_show(s, i, h, z))
            except Exception as e:                # Tk gone / not in mainloop
                _dbg(f"[scout] hand-off: {e}")

    def _scout_show(self, seq, img, hits=(), zoom=1.0):
        """Main thread: put the new picture up in place of the old one, with
        its tag hover spots [(x0, y0, x1, y1, title, why)] and text zoom."""
        if seq < self._scout_shown_seq or self._scout_canvas is None:
            return
        self._scout_shown_seq = seq
        try:
            from PIL import ImageTk
            photo = ImageTk.PhotoImage(img)
        except Exception as e:
            _dbg(f"[scout] show: {e}")
            return
        cv = self._scout_canvas
        cv.itemconfigure(self._scout_img_item, image=photo)
        cv.configure(scrollregion=(0, 0, img.width, img.height))
        self._scout_photo = photo                 # Tk drops unreferenced images
        self._scout_hits, self._scout_zoom = list(hits or ()), float(zoom or 1.0)
        self._scout_tip_hide()
        if self._scout_mouse is not None:         # the tag under the mouse may have moved
            self._scout_hover(*self._scout_mouse)

    # ── tag hover box: why the player got the tag ───────────────────────────
    def _scout_hover(self, x, y):
        """Mouse at canvas-window (x, y): show the hovered tag's reason, or
        nothing. Drawn on the canvas itself, so no window opens or takes
        focus (the game may be in front)."""
        self._scout_mouse = (x, y)
        cv = self._scout_canvas
        if cv is None:
            return
        px, py = cv.canvasx(x), cv.canvasy(y)
        hit = next((h for h in self._scout_hits
                    if h[0] <= px < h[2] and h[1] <= py < h[3]), None)
        cur = "hand2" if hit is not None and len(hit) > 6 and hit[6] else ""
        if cur != getattr(self, "_scout_cursor", ""):
            self._scout_cursor = cur
            cv.config(cursor=cur)
        if hit == self._scout_tip_for:
            return
        self._scout_tip_hide()
        if hit is None or not (hit[4] or hit[5]):
            return
        self._scout_tip_for = hit
        x0, y0, x1, y1, title, why = hit[:6]
        z = max(1.0, self._scout_zoom)
        pad, gap, wrap = round(10 * z), round(4 * z), round(430 * z)
        size = max(9, round(10 * z))
        t1 = cv.create_text(0, 0, anchor="nw", text=title, fill=GOLD, width=wrap,
                            font=("Segoe UI", size, "bold"), tags="scout_tip")
        b1 = cv.bbox(t1)
        h_txt = b1[3] - b1[1]
        w_txt = b1[2] - b1[0]
        t2 = None
        if why:
            t2 = cv.create_text(0, h_txt + gap, anchor="nw", text=why, fill="#cdd6e0",
                                width=wrap, font=("Segoe UI", size), tags="scout_tip")
            b2 = cv.bbox(t2)
            h_txt = b2[3] - b1[1]
            w_txt = max(w_txt, b2[2] - b2[0])
        bw, bh = w_txt + 2 * pad, h_txt + 2 * pad
        # under the pill, or above it when that runs off the bottom; kept
        # inside the visible part of the page
        vx0, vy0 = cv.canvasx(0), cv.canvasy(0)
        vx1, vy1 = vx0 + cv.winfo_width(), vy0 + cv.winfo_height()
        bx = min(max(vx0 + 4, x0), vx1 - bw - 4)
        by = y1 + gap
        if by + bh > vy1 - 4:
            by = max(vy0 + 4, y0 - gap - bh)
        cv.move("scout_tip", bx + pad - b1[0], by + pad - b1[1])
        box = cv.create_rectangle(bx, by, bx + bw, by + bh, fill="#08111b",
                                  outline="#785a28", width=max(1, round(z)),
                                  tags="scout_tip")
        cv.tag_lower(box, t1)

    def _scout_click(self, x, y):
        """A click on the page: a pick suggestion (hit with ("pick", cid))
        is hovered in champ select on a worker thread."""
        cv = self._scout_canvas
        if cv is None:
            return
        px, py = cv.canvasx(x), cv.canvasy(y)
        hit = next((h for h in self._scout_hits
                    if h[0] <= px < h[2] and h[1] <= py < h[3] and len(h) > 6 and h[6]), None)
        if hit is None:
            return
        kind, cid = hit[6][0], hit[6][1]
        if kind == "pick" and cid:
            name = hit[4].split(":")[0]
            threading.Thread(target=self._draft_select, args=(cid, name), daemon=True).start()

    def _scout_tip_hide(self, *_):
        self._scout_tip_for = None
        if self._scout_canvas is not None:
            self._scout_canvas.delete("scout_tip")

    def _scout_leave(self, _e=None):
        self._scout_mouse = None
        self._scout_tip_hide()

    def _scout_assets_ready(self):
        """Asset thread: pictures arrived — repaint with them."""
        self._scout_assets_gen = getattr(self, "_scout_assets_gen", 0) + 1
        try:
            self.after(0, lambda: self._render_scouting(force=True))
        except Exception:
            pass

    def _scout_status_text(self, roster):
        if not roster:
            return self._SCOUT_IDLE_MSG
        n_ally = sum(1 for p in roster if p["ally"])
        src = self._scout_source or "lobby"
        if len(roster) > n_ally:
            extra = f", {len(roster) - n_ally} enemies"
        elif src == "champ select":
            extra = " — enemy names hidden until the game starts"
        else:
            extra = ""
        txt = f"Scouting {n_ally} allies{extra}  ({src})"
        if self._scout_frozen:
            txt += "  ·  held since the loading screen"
        return txt

    def _scout_lane_hint(self, p, data):
        cid = int(p.get("cid") or 0)
        if not cid and p.get("champ"):
            try:
                cid = int(self.ddragon.find_id_fuzzy(p["champ"]) or 0)
            except Exception:
                cid = 0
        roles, croles = _scout_role_shares(data, cid, p.get("champ"))
        return {"pos": p.get("pos"), "pref": p.get("pref"), "spells": p.get("spells"),
                "roles": roles, "champ_roles": croles,
                "classes": self.ddragon.tags(cid) if cid else []}

    def _scout_page_model(self):
        """Main thread: everything the page shows, as plain data for the
        paint thread (scout_paint.ScoutPainter.page)."""
        cv = self._scout_canvas
        W = cv.winfo_width()
        if W < 200:   # not laid out yet — estimate from the window
            W = max(480, self.winfo_width() - 196 - 2 * 18 - 18)
        self._scout_wrap_w = W
        try:
            scale = float(cv.winfo_fpixels("1i")) / 96.0
        except Exception:
            scale = 1.0
        roster = list(self._scout_roster)
        if hasattr(self, "_scout_status_var"):
            self._scout_status_var.set(self._scout_status_text(roster))
        H = cv.winfo_height()
        # the page fits the window: the painter picks how much detail fits
        m = {"width": W, "height": H if H >= 120 else 0, "scale": scale,
             "assets_gen": getattr(self, "_scout_assets_gen", 0)}
        if not roster:
            m.update(mode="empty", empty=(
                "Nobody to scout yet. The page fills in as soon as you're in a "
                "lobby, champ select or a game."))
            return m
        cache = self._scout_view_cache()
        source = self._scout_source
        duo = self._scout_duo_tags(roster, cache)
        key = lambda p: (p["name"], p["tag"])
        allies = [p for p in roster if p["ally"]]
        enemies = [p for p in roster if not p["ally"]]
        lanes = {}
        if self._scout_map in (0, 11):            # lanes only on Summoner's Rift
            for team in (allies, enemies):
                hints = [self._scout_lane_hint(p, cache.get(key(p))) for p in team]
                for p, lane in zip(team, _scout_assign_lanes(hints)):
                    lanes[key(p)] = lane
        board = bool(allies and enemies)
        me = tuple(self._scout_me) if self._scout_me else None

        def card(p):
            if p is None:
                return None
            k = key(p)
            return _scout_card_model(p, cache.get(k), duo.get(k, []), self.ddragon,
                                     me=k == me, source=source,
                                     lane=lanes.get(k))
        order = lambda p: (SCOUT_LANES.index(lanes[key(p)]) if lanes.get(key(p)) else 9,
                           p["name"].lower())
        if board:
            # the ten-man board: one row per lane, your player vs theirs
            A, E = sorted(allies, key=order), sorted(enemies, key=order)
            rows = []
            for lane in SCOUT_LANES:
                a = next((p for p in A if lanes.get(key(p)) == lane), None)
                e = next((p for p in E if lanes.get(key(p)) == lane), None)
                if a or e:
                    rows.append((card(a), card(e), lane))
            la = [p for p in A if not lanes.get(key(p))]
            le = [p for p in E if not lanes.get(key(p))]
            for i in range(max(len(la), len(le))):
                rows.append((card(la[i] if i < len(la) else None),
                             card(le[i] if i < len(le) else None), None))
            profs = lambda team: [(cache.get(key(p)) or {}).get("prof") or {} for p in team]
            m.update(mode="teams", rows=rows,
                     teams={"ally": _scout_avg_rank(profs(allies)),
                            "enemy": _scout_avg_rank(profs(enemies))})
        else:
            m.update(mode="list", cards=[card(p) for p in sorted(roster, key=order)])
        if source in ("lobby", "champ select"):
            m["bans"], m["hint"] = self._scout_bans_model(roster, enemies, cache)
        if source == "champ select" and self._scout_map in (0, 11):
            m["picks"] = self._draft_model()
        return m

    def _scout_bans_model(self, roster, enemies, cache):
        """(ban block, hint) for the top of the page — only while bans are
        still possible. In ranked solo/flex champ select Riot hides enemy
        identities, so there is nothing to score — the hint says so."""
        if not enemies:
            if self._scout_source == "champ select":
                return None, ("Ban suggestions need the enemy roster — Riot hides it "
                              "in ranked solo/flex champ select. They appear in Clash, "
                              "custom and tournament-draft lobbies, where the enemy "
                              "team is visible.")
            return None, None
        sugg = self._scout_ban_suggestions(roster, cache, n=5, exclude=self._scout_banned)
        live = [p for p in enemies if not p.get("bot")]
        pending = sum(1 for p in live if (p["name"], p["tag"]) not in cache)
        note = ("weighted toward narrow champion pools"
                + (f"  ·  {pending} enemy fetch{'es' if pending != 1 else ''} pending"
                   if pending else ""))
        top = (sugg[0]["score"] if sugg else 0) or 1.0
        items = []
        for e in sugg:
            try:
                cid = int(self.ddragon.find_id_fuzzy(e["champ"]) or 0)
            except Exception:
                cid = 0
            items.append({"cid": cid, "name": e["champ"], "why": e["why"],
                          "frac": round(max(0.0, min(1.0, e["score"] / top)), 3)})
        empty = ("Nothing to ban yet — waiting on enemy data." if pending
                 else "No enemy champion data to score.")
        return {"items": items, "note": note, "empty": empty}, None

    # ── pick suggestions (champ select) ───────────────────────────────────────
    @staticmethod
    def _draft_state_from_session(sess, role_cfg=None, pickable=None):
        """The draft as plain data (see _draft_suggest), or None when you're
        not in this session. Ally hovers count as their picks; enemy picks
        show once locked. `locked` = your own pick is done."""
        if not isinstance(sess, dict):
            return None
        me = sess.get("localPlayerCellId")
        mine = [p for p in sess.get("myTeam") or [] if p.get("cellId") == me]
        if me is None or not mine:
            return None
        my = mine[0]
        cid_of = lambda p: int(p.get("championId") or p.get("championPickIntent") or 0)
        acts = [a for g in sess.get("actions") or [] for a in g or []]
        locked = any(a.get("type") == "pick" and a.get("actorCellId") == me
                     and a.get("completed") for a in acts)
        pos = _draft_pos(my.get("assignedPosition"))
        hover = cid_of(my)
        taken = set()
        for k in ("myTeamBans", "theirTeamBans"):
            taken.update(int(c) for c in (sess.get("bans") or {}).get(k) or [] if int(c or 0))
        for a in acts:
            if a.get("completed") and a.get("actorCellId") != me and int(a.get("championId") or 0):
                taken.add(int(a["championId"]))
        for p in sess.get("theirTeam") or []:
            if int(p.get("championId") or 0):
                taken.add(int(p["championId"]))
        allies = [{"cid": cid_of(p), "pos": _draft_pos(p.get("assignedPosition"))}
                  for p in sess.get("myTeam") or [] if p.get("cellId") != me]
        enemies = [{"cid": int(p.get("championId") or 0),
                    "pos": _draft_pos(p.get("assignedPosition"))}
                   for p in sess.get("theirTeam") or []]
        lcu_role = next((r for r, op in OPGG_POSITION.items() if op == pos), None)
        picks = [int(c) for c in ((role_cfg or {}).get(lcu_role) or {}).get("picks", [])] \
            if lcu_role else []
        return {"pos": pos, "hover": hover, "locked": locked, "allies": allies,
                "enemies": enemies, "taken": sorted(taken),
                "pickable": sorted(pickable) if pickable else None, "picks": picks}

    def _draft_read(self):
        """Main-watcher helper: the current champ-select draft, with your role
        filled in from your recent games when the queue assigns none."""
        r = self._lcu.get("/lol-champ-select/v1/session")
        if r.status_code != 200:
            return None
        pickable = None
        try:
            rp = self._lcu.get("/lol-champ-select/v1/pickable-champion-ids")
            if rp.status_code == 200 and isinstance(rp.json(), list):
                pickable = [int(c) for c in rp.json()]
        except Exception:
            pass
        st = self._draft_state_from_session(r.json(), self.cfg.get("roleChampions"), pickable)
        if st and not st["pos"]:
            mine = self._scout_cache.get(tuple(self._scout_me)) if self._scout_me else None
            lane = _scout_main_role((mine or {}).get("deep") or [])
            st["pos"] = _draft_pos(lane) if lane else ""
            st["pos_guess"] = bool(st["pos"])
        return st

    @staticmethod
    def _draft_pick_action(sess):
        """Your own pick action that isn't locked yet (the one in progress
        first), or None. Hovering = PATCHing its championId, not completing."""
        if not isinstance(sess, dict):
            return None
        me = sess.get("localPlayerCellId")
        if me is None:
            return None
        acts = [a for g in sess.get("actions") or [] for a in g or []
                if a.get("type") == "pick" and a.get("actorCellId") == me]
        if any(a.get("completed") for a in acts):
            return None
        open_ = [a for a in acts if not a.get("completed")]
        return next((a for a in open_ if a.get("isInProgress")), open_[0] if open_ else None)

    def _draft_select(self, cid, name=""):
        """Clicked a pick suggestion: hover that champion in the client (never
        locks it). It becomes your pick the same way a hover by hand does, so
        auto-pick locks it instead of the priority list. Worker thread."""
        cid = int(cid or 0)
        name = name or (self.ddragon.name(cid) if self.ddragon else f"#{cid}")
        eng = self._engine
        try:
            r = self._lcu.get("/lol-champ-select/v1/session")
            sess = r.json() if r.status_code == 200 else None
            act = self._draft_pick_action(sess)
            if not cid or act is None:
                self.log(f"Can't select {name}: no pick of yours is open in champ select.")
                return
            st = self._draft_state_from_session(sess) or {}
            pickable = eng._get_pickable_ids()
            if cid in set(st.get("taken") or ()) or cid not in pickable:
                self.log(f"Can't select {name}: it's banned, taken or not owned.")
                return
            aid = int(act.get("id", -1))
            before = eng._user_pick.get(aid)
            # Claim it as your pick BEFORE the hover lands, so the auto-pick
            # loop never re-hovers its own choice over it in between.
            eng._user_pick[aid] = cid
            eng._pick_rejected.get(aid, set()).discard(cid)
            if eng._commit_action(act, cid, complete=False):
                self.log(f"Selected {name} from the pick suggestions"
                         + (" — that's what will be locked." if self.cfg.get("autoPick") else "."))
                draft = self._draft_read()          # show the new hover right away
                if draft is not None:
                    self._draft_state = draft
                    self.after(0, self._render_scouting)
            else:
                if before is None:
                    eng._user_pick.pop(aid, None)
                else:
                    eng._user_pick[aid] = before
                self.log(f"The client didn't accept {name} as your hover.")
        except Exception as e:
            self.log(f"Selecting {name} failed: {e}")

    def _draft_mine(self):
        return (self._scout_cache.get(tuple(self._scout_me)) or {}) if self._scout_me else {}

    def _draft_cands_now(self, st=None):
        st = st or self._draft_state
        if not st or not st.get("pos"):
            return []
        pk = st.get("pickable")
        return _draft_candidates(st["pos"], st.get("picks"), self._draft_mine(),
                                 self._draft_data.get("meta"),
                                 set(pk) if pk else None, st.get("taken"), st.get("hover"))

    def _draft_kick(self):
        if self._draft_busy:
            self._draft_again = True
            return
        self._draft_busy = True
        threading.Thread(target=self._draft_worker, daemon=True).start()

    def _draft_worker(self):
        try:
            while True:
                self._draft_again = False
                try:
                    self._draft_fetch_once()
                except Exception as e:
                    _dbg(f"[draft] fetch: {e}")
                if not self._draft_again:
                    break
        finally:
            self._draft_busy = False

    def _draft_fetch_once(self):
        """Fill self._draft_data for the current draft from op.gg: the lane
        meta (once per 6 h), each candidate's matchup table and damage type,
        each ally's damage type and best partners in your role. Everything is
        kept for the session, so a new pick costs one or two calls."""
        st = self._draft_state
        if not st or st.get("locked") or not st.get("pos"):
            return
        D, dd = self._draft_data, self.ddragon
        pos = st["pos"]
        if not D["meta"] or time.time() - self._draft_meta_at > 6 * 3600:
            rec = _parse_opgg_record(self._opgg_mcp("lol_list_lane_meta_champions", {
                "position": "all", "desired_output_fields": [
                    f"data.positions.{p}[].{{champion,role_rate,win_rate,tier,play}}"
                    for p in DRAFT_POSITIONS]}))
            meta = _draft_parse_meta(rec, dd)
            if any(meta.values()):
                D["meta"] = meta
                self._draft_meta_at = time.time()
                self.after(0, self._render_scouting)
        meta = D["meta"]
        allies = [a for a in st["allies"] if a["cid"]]
        a_lanes = _draft_guess_lanes([a["cid"] for a in allies], meta,
                                     {a["cid"]: a["pos"] for a in allies if a["pos"]})
        opp = _draft_opponent(st, meta)
        ocid = opp["cid"] if opp else 0
        jobs = []
        for cid in self._draft_cands_now(st):
            if ocid and ocid != cid and (cid, ocid, pos) not in D["match"]:
                jobs.append(("guide", cid, pos))      # the matchup (and role WR)
            elif (cid, pos) not in D["champ"]:
                jobs.append(("guide", cid, pos))
            if cid not in D["dmg"]:
                jobs.append(("dmg", cid, pos))
        for a in allies:
            ap = a_lanes.get(a["cid"]) or ""
            if a["cid"] not in D["dmg"]:
                jobs.append(("dmg", a["cid"], ap or "mid"))
            if ap and ap != pos and (a["cid"], ap, pos) not in D["syn"]:
                jobs.append(("syn", a["cid"], ap))
        if not jobs:
            return

        def run(job):
            kind, cid, p = job
            nm = dd.opgg_name(cid) if dd else None
            try:
                if not nm:
                    raise ValueError(f"no op.gg name for {cid}")
                if kind == "guide":
                    on = (dd.opgg_name(ocid) if ocid and ocid != cid else None) or nm
                    j = json.loads(self._opgg_mcp("lol_get_lane_matchup_guide", {
                        "my_champion": nm, "opponent_champion": on, "position": p}, 30))
                    g = _draft_parse_guide(j, p)
                    D["champ"].setdefault((cid, p), g)
                    if on != nm:
                        D["match"][(cid, ocid, p)] = g
                elif kind == "dmg":
                    rec = _parse_opgg_record(self._opgg_mcp("lol_get_champion_analysis", {
                        "champion": nm, "position": p, "game_mode": "ranked",
                        "desired_output_fields": ["data.damage_type"]}))
                    D["dmg"][cid] = str((((rec or {}).get("data") or {}).get("damage_type")) or "")
                else:
                    rec = _parse_opgg_record(self._opgg_mcp("lol_get_champion_synergies", {
                        "champion": nm, "my_position": p, "synergy_position": pos,
                        "desired_output_fields": [
                            "data.synergies[].{synergy_champion_id,play,win_rate}"]}))
                    rows = (((rec or {}).get("data") or {}).get("synergies")) or []
                    D["syn"][(cid, p, pos)] = {
                        int(r["synergy_champion_id"]): (int(r.get("play") or 0),
                                                        float(r.get("win_rate") or 0))
                        for r in rows if isinstance(r, dict) and r.get("synergy_champion_id")}
            except Exception as e:
                _dbg(f"[draft] {kind} {nm or cid} {p}: {e}")
                if kind == "guide":   # still score it, on the patch numbers alone
                    D["champ"].setdefault((cid, p), {
                        "wr": (meta.get(p) or {}).get(cid, {}).get("wr", 0.5), "vs": {}})
                    if ocid and ocid != cid:
                        D["match"][(cid, ocid, p)] = {}
                elif kind == "dmg":
                    D["dmg"][cid] = ""
                else:
                    D["syn"][(cid, p, pos)] = {}
            self.after(0, self._render_scouting)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(4) as ex:
            list(ex.map(run, jobs))

    def _draft_model(self):
        """The PICK SUGGESTIONS block, or None outside your own pick."""
        st = self._draft_state
        if not st or st.get("locked"):
            return None
        pos = st.get("pos")
        if not pos:
            return {"items": [], "sub": "", "note": "",
                    "empty": "No role to suggest for: this queue assigns none and your "
                             "recent games don't show a main role."}
        D = self._draft_data
        res = _draft_suggest(dict(st, cands=self._draft_cands_now(st)), D, self._draft_mine(),
                             self.ddragon.name, self.ddragon.tags)
        opp = res.get("opp")
        sub = DRAFT_POS_LABEL.get(pos, pos) + (" (from your recent games)" if st.get("pos_guess") else "")
        if opp:
            sub += f"  ·  vs {opp['name']}" + ("" if opp["sure"] else " (probably)")
        else:
            sub += "  ·  lane opponent not picked yet"
        items = res["items"]
        lo = min((e["score"] for e in items), default=0)
        hi = max((e["score"] for e in items), default=0)
        out = []
        for e in items:
            parts = sorted(e["parts"], key=lambda p: -abs(p[1]))
            chips = [[l, f"{d:+.0f}", "good" if d >= 0.5 else ("bad" if d <= -0.5 else None)]
                     for l, d, _w in parts if abs(d) >= 0.5][:4]
            out.append({
                "cid": e["cid"], "name": e["name"], "score": f"{e['score']:+.0f}",
                "mood": "good" if e["score"] >= 0.5 else ("bad" if e["score"] <= -0.5 else None),
                "frac": round(0.15 + 0.85 * (e["score"] - lo) / (hi - lo), 3) if hi > lo else 1.0,
                "chips": chips, "hover": e["hover"],
                "why": "  ".join(w for _l, d, w in parts[:2] if abs(d) >= 0.5) or parts[0][2],
                "tip": "\n".join(f"{l} {d:+.1f}: {w}" for l, d, w in e["parts"])
                       + (f"\nTip vs {opp['name']}: {e['tip']}" if e.get("tip") and opp else "")})
        pending = res.get("pending", 0) + res.get("loading", 0)
        if pending and not self._draft_busy:
            self._draft_kick()      # new candidates (e.g. your own games just loaded)
        note = ("op.gg this patch + your own games; points ≈ win-rate %"
                + (f"  ·  loading {pending}" if pending else ""))
        empty = ("Loading op.gg data…" if pending or not D.get("meta") else
                 f"Nothing to suggest — add champions to your {DRAFT_POS_LABEL.get(pos, pos)} "
                 f"Pick Priority list.")
        return {"items": out, "sub": sub, "note": note, "empty": empty}

    # ── Champion portrait icons (for the squishy pick/ban chips) ───────────────
    def request_icon_prefetch(self):
        """Fetch+cache icons for any champion currently on a list that isn't
        cached yet. Safe to call often — it's a cheap no-op once everything
        referenced is already cached."""
        threading.Thread(target=self._prefetch_icons, daemon=True).start()

    def _prefetch_icons(self):
        ids = set()
        for role in ROLES + [ARAM_ROLE]:
            for key in ("picks", "bans"):
                ids.update(int(c) for c in
                           self.cfg["roleChampions"].get(role, {}).get(key, []))
        ids.update(int(c) for c in self.cfg.get("permaBans", []))
        got_new = False
        for cid in ids:
            if cid in self._icon_images or cid in self._icon_pil_cache:
                continue
            pil_img = self._load_circular_icon(cid)
            if pil_img is not None:
                self._icon_pil_cache[cid] = pil_img
                got_new = True
        if got_new:
            self.after(0, self._materialize_icons)

    def _load_circular_icon(self, cid, size=None):
        """Off-main-thread: download/cache the raw icon then mask it into a
        circular RGBA PIL image sized to the chip's diameter, with an
        anti-aliased (supersampled) circular edge. None on failure."""
        try:
            from PIL import Image, ImageDraw
            if size is None:
                size = ChampionChip.HEIGHT
            path = self.ddragon.icon_file(cid)
            if not path:
                return None
            im = Image.open(path).convert("RGBA").resize((size, size), Image.LANCZOS)
            ss = 4
            mask = Image.new("L", (size * ss, size * ss), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, size * ss - 1, size * ss - 1), fill=255)
            mask = mask.resize((size, size), Image.LANCZOS)   # smooth circle edge
            im.putalpha(mask)
            return im
        except Exception:
            return None

    def _materialize_icons(self):
        """Main thread only: PhotoImage objects must be created on the Tk
        thread. Turns any pending PIL images into real PhotoImages, then
        refreshes the champion lists so the new icons actually show up."""
        try:
            from PIL import ImageTk
        except Exception:
            self._icon_pil_cache.clear()
            return
        for cid, pil_img in list(self._icon_pil_cache.items()):
            if cid not in self._icon_images:
                try:
                    self._icon_images[cid] = ImageTk.PhotoImage(pil_img)
                except Exception:
                    pass
        self._icon_pil_cache.clear()
        self._refresh_all()

    def get_champ_icon(self, cid):
        return self._icon_images.get(int(cid))

    # ── UI construction ───────────────────────────────────────────────────────
    def _build_ui(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=DARK)

        # Top header bar (logo + connection status)
        self._build_header()

        # Body: left sidebar navigation + stacked content pages
        body = tk.Frame(self, bg=DARK)
        body.pack(fill="both", expand=True)

        sidebar = tk.Frame(body, bg=SIDEBAR, width=196)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)

        # Thin gold rule separating sidebar from content
        tk.Frame(body, bg=EDGE_GOLD, width=1).pack(side="left", fill="y")

        content = tk.Frame(body, bg=DARK)
        content.pack(side="left", fill="both", expand=True)
        content.rowconfigure(0, weight=1)
        content.columnconfigure(0, weight=1)

        # Build each page into its own frame, all stacked in cell (0,0).
        pages = [
            ("Dashboard", self._build_dashboard),
            ("Champions", self._build_champions),
            ("Builds",    self._build_builds),
            ("Scouting",  self._build_scouting),
            ("Logs",      self._build_log),
            ("Settings",  self._build_settings),
        ]
        for name, builder in pages:
            frame = tk.Frame(content, bg=DARK)
            frame.grid(row=0, column=0, sticky="nsew")
            self._pages[name] = frame
            builder(frame)

        # Sidebar nav — Settings pinned to the bottom, like the mockup.
        self._nav_button(sidebar, "Dashboard")
        self._nav_button(sidebar, "Champions")
        self._nav_button(sidebar, "Builds")
        self._nav_button(sidebar, "Scouting")
        self._nav_button(sidebar, "Logs")
        tk.Frame(sidebar, bg=EDGE_GOLD, height=1).pack(
            fill="x", padx=18, pady=(14, 14))
        self._nav_button(sidebar, "Settings")

        self._show_page("Dashboard")

    def _build_header(self):
        hdr = tk.Frame(self, bg=HEADER, height=68)
        hdr.pack(fill="x")
        hdr.pack_propagate(False)

        # Hextech emblem: nested diamonds with a teal gem core + corner ticks.
        logo = tk.Canvas(hdr, width=56, height=56, bg=HEADER,
                         highlightthickness=0, bd=0)
        logo.pack(side="left", padx=(22, 12), pady=6)
        cx, cy = 28, 28
        logo.create_polygon(cx, 4, 52, cy, cx, 52, 4, cy,
                            outline=GOLD, fill="", width=2)
        logo.create_polygon(cx, 12, 44, cy, cx, 44, 12, cy,
                            outline=EDGE_GOLD, fill="", width=1)
        logo.create_polygon(cx, 20, 36, cy, cx, 36, 20, cy,
                            outline=GOLD, fill=TEAL)
        # tiny gold ticks at the four outer points
        for (x, y) in ((cx, 4), (52, cy), (cx, 52), (4, cy)):
            logo.create_oval(x - 1, y - 1, x + 1, y + 1, fill=BRIGHT_GOLD,
                             outline=BRIGHT_GOLD)

        tk.Label(hdr, text="LOL CLIENT TOOL", bg=HEADER, fg=TEXT_BRIGHT,
                 font=("Segoe UI", 16, "bold")).pack(side="left")
        tk.Label(hdr, text=f"v{APP_VERSION}", bg=HEADER, fg=GOLD,
                 font=("Segoe UI", 9)).pack(side="left", padx=(8, 0), pady=(6, 0))

        # Right side: three status readouts, all the same size & style.
        # Order (right→left): Client · Relay · Ping.
        self._lbl_conn = tk.Label(hdr, text="● Client: waiting",
                                  bg=HEADER, fg=MUTED, font=FONT_STATUS)
        self._lbl_conn.pack(side="right", padx=(0, 24))
        self._lbl_relay = tk.Label(hdr, text="● Relay: not set",
                                   bg=HEADER, fg=MUTED, font=FONT_STATUS)
        self._lbl_relay.pack(side="right", padx=(0, 18))
        self._lbl_ping = tk.Label(hdr, text="● Ping: —", bg=HEADER, fg=MUTED,
                                  font=FONT_STATUS)
        self._lbl_ping.pack(side="right", padx=(0, 18))

        # Gold double-rule beneath the header (bright over dim).
        tk.Frame(self, bg=GOLD,      height=1).pack(fill="x")
        tk.Frame(self, bg=EDGE_GOLD, height=1).pack(fill="x")

    def _nav_button(self, sidebar, name, suffix=None, suffix_fg=None):
        """Sidebar nav row. `suffix` adds a small fixed-color badge after the
        page name (e.g. a red "(beta)") that doesn't affect the page key."""
        row = tk.Frame(sidebar, bg=SIDEBAR, height=52)
        row.pack(fill="x")
        row.pack_propagate(False)
        accent = tk.Frame(row, bg=SIDEBAR, width=3)
        accent.pack(side="left", fill="y")
        lbl = tk.Label(row, text=name, bg=SIDEBAR, fg=MUTED,
                       font=("Segoe UI", 12), anchor="w")
        suf = None
        if suffix:
            lbl.pack(side="left", padx=(21, 0))
            suf = tk.Label(row, text=suffix, bg=SIDEBAR, fg=suffix_fg or RED,
                           font=("Segoe UI", 9), anchor="w")
            suf.pack(side="left", padx=(5, 0), pady=(3, 0))
            self._nav_suffixes[name] = suf
        else:
            lbl.pack(side="left", fill="both", expand=True, padx=(21, 0))
        self._nav_rows[name] = (row, accent, lbl)

        def _enter(_e):
            if self._active_page != name:
                row.config(bg=NAV_ACTIVE); lbl.config(bg=NAV_ACTIVE, fg=TEXT)
                if suf: suf.config(bg=NAV_ACTIVE)
        def _leave(_e):
            if self._active_page != name:
                row.config(bg=SIDEBAR); lbl.config(bg=SIDEBAR, fg=MUTED)
                if suf: suf.config(bg=SIDEBAR)
        for w in (row, lbl, accent) + ((suf,) if suf else ()):
            w.bind("<Button-1>", lambda _e, n=name: self._show_page(n))
            w.bind("<Enter>", _enter)
            w.bind("<Leave>", _leave)

    _active_page = None

    def _show_page(self, name):
        self._active_page = name
        for n, (row, accent, lbl) in self._nav_rows.items():
            on = (n == name)
            row.config(bg=NAV_ACTIVE if on else SIDEBAR)
            accent.config(bg=GOLD if on else SIDEBAR)
            lbl.config(bg=NAV_ACTIVE if on else SIDEBAR,
                       fg=GOLD if on else MUTED,
                       font=("Segoe UI", 12, "bold") if on
                            else ("Segoe UI", 12))
            suf = self._nav_suffixes.get(n)
            if suf:
                suf.config(bg=NAV_ACTIVE if on else SIDEBAR)
        self._pages[name].tkraise()

    def _build_champions(self, parent):
        # ── Inline ornamented header: diamond + CHAMPIONS + rule + op.gg ───────
        head = tk.Frame(parent, bg=DARK)
        head.pack(fill="x", padx=30, pady=(20, 14))
        tk.Button(head, text="⭳  op.gg Auto-fill", bg=BTN_BG, fg=GOLD,
                  activebackground=BTN_HOV, activeforeground=GOLD, relief="flat",
                  cursor="hand2", padx=14, pady=5, font=FONT_BTN,
                  command=self._open_opgg_dialog).pack(side="right", padx=(14, 0))
        dia = tk.Canvas(head, width=12, height=12, bg=DARK,
                        highlightthickness=0, bd=0)
        dia.create_polygon(6, 0, 12, 6, 6, 12, 0, 6, fill=GOLD, outline=GOLD)
        dia.pack(side="left", padx=(0, 9), pady=(3, 0))
        tk.Label(head, text="CHAMPIONS", bg=DARK, fg=GOLD,
                 font=FONT_SECTION).pack(side="left")
        tk.Frame(head, bg=EDGE_GOLD, height=1).pack(
            side="left", fill="x", expand=True, padx=(14, 14))

        # ── Role tabs — the highlighted tab marks the active role. ─────────────
        sel = tk.Frame(parent, bg=DARK)
        sel.pack(fill="x", padx=30, pady=(0, 14))
        tk.Label(sel, text="EDITING ROLE", bg=DARK, fg=FAINT,
                 font=FONT_HINT).pack(side="left", padx=(0, 12), pady=(4, 0))

        # ── Permaban panel — same card language as the pick/ban lists. ─────────
        pb_card = HexCard(parent, fill=CARD, border=CARD_BORDER, autofit=True)
        pb_card.pack(fill="x", padx=30, pady=(0, 4))
        pbb = pb_card.body

        pb_hdr = tk.Frame(pbb, bg=CARD)
        pb_hdr.pack(fill="x", padx=16, pady=(12, 0))
        pdia = tk.Canvas(pb_hdr, width=11, height=11, bg=CARD,
                         highlightthickness=0, bd=0)
        pdia.create_polygon(5, 0, 11, 5, 5, 11, 0, 5, fill=RED, outline=RED)
        pdia.pack(side="left", padx=(0, 8), pady=(3, 0))
        tk.Label(pb_hdr, text="PERMABAN", bg=CARD, fg=RED,
                 font=FONT_SECTION).pack(side="left")
        tk.Label(pb_hdr, text="banned first every game · any role", bg=CARD,
                 fg=FAINT, font=FONT_HINT).pack(side="left", padx=(10, 0),
                                                pady=(4, 0))

        # Add row: entry + button, with the autocomplete dropdown below it.
        pg = tk.Frame(pbb, bg=CARD)
        pg.pack(fill="x", padx=16, pady=(10, 0))
        pg.columnconfigure(1, weight=1)

        self._perma_var = tk.StringVar()
        tk.Label(pg, text="Add:", bg=CARD, fg=TEXT,
                 font=FONT_SMALL).grid(row=0, column=0, sticky="w", pady=(2, 0))
        pe = tk.Entry(pg, textvariable=self._perma_var, bg=FIELD_BG, fg=WHITE,
                      relief="flat", insertbackground=WHITE, font=FONT_SMALL,
                      highlightthickness=1, highlightbackground=EDGE_GOLD,
                      highlightcolor=GOLD)
        pe.grid(row=0, column=1, sticky="we", padx=8, ipady=4)
        pe.bind("<Return>", lambda *_: self._perma_enter())
        tk.Button(pg, text="＋ Add", bg=BTN_BG, fg=GOLD, width=8,
                  activebackground=BTN_HOV, activeforeground=GOLD,
                  relief="flat", cursor="hand2", font=FONT_BTN,
                  command=self._add_permaban).grid(row=0, column=2, sticky="we")

        # Live autocomplete dropdown — grid row 1, shown only while typing.
        self._perma_ac = tk.Listbox(pg, bg=FIELD_BG, fg=WHITE,
                                    selectbackground=RED, selectforeground=WHITE,
                                    relief="flat", height=5, font=FONT_SMALL,
                                    highlightthickness=1, highlightbackground=EDGE_GOLD)
        self._perma_var.trace_add("write", self._perma_ac_update)
        self._perma_ac.bind("<<ListboxSelect>>", self._perma_ac_select)

        # Current permabans as squishy champion chips (portraits + drag-reorder
        # + per-chip × remove) — same interface as the pick/ban lists, no stats.
        self._perma_list = ChampionList(
            pbb, RED, bg=CARD, get_icon=self.get_champ_icon, autosize=True,
            on_reorder=self._reorder_permabans, on_remove=self._remove_permaban)
        self._perma_list.pack(fill="x", padx=16, pady=(8, 12))

        # ── Per-role pick / ban lists ──────────────────────────────────────────
        holder = tk.Frame(parent, bg=DARK)
        holder.pack(fill="both", expand=True)

        self._role_frames: dict = {}
        self._role_btns:   dict = {}
        for role in ROLES:
            rf = tk.Frame(holder, bg=DARK)
            self._role_frames[role] = rf
            self._role_panels[role] = RolePanel(rf, role, self)

        def show_role(role):
            for rf in self._role_frames.values():
                rf.pack_forget()
            self._role_frames[role].pack(fill="both", expand=True)
            for r, b in self._role_btns.items():
                active = (r == role)
                b.config(bg=(GOLD if active else BTN_BG),
                         fg=(DARK if active else TEXT))

        for role in ROLES:
            b = tk.Button(sel, text=ROLE_LABEL[role], bg=BTN_BG, fg=TEXT,
                          activebackground=_shade(GOLD, 1.05), relief="flat",
                          cursor="hand2", padx=18, pady=6, font=FONT_BTN,
                          command=lambda r=role: show_role(r))
            b.pack(side="left", padx=(0, 6))
            self._role_btns[role] = b

        # ARAM: one list (no bans) that drives bench swaps and rerolls.
        rf = tk.Frame(holder, bg=DARK)
        self._role_frames[ARAM_ROLE] = rf
        self._role_panels[ARAM_ROLE] = RolePanel(rf, ARAM_ROLE, self, aram=True)
        b = tk.Button(sel, text=ROLE_LABEL[ARAM_ROLE], bg=BTN_BG, fg=TEXT,
                      activebackground=_shade(GOLD, 1.05), relief="flat",
                      cursor="hand2", padx=18, pady=6, font=FONT_BTN,
                      command=lambda: show_role(ARAM_ROLE))
        b.pack(side="left", padx=(14, 0))
        self._role_btns[ARAM_ROLE] = b

        show_role(ROLES[0])   # default to Top

    # ── Dashboard helpers ──────────────────────────────────────────────────────
    def _section_header(self, parent, text, padx=0, pady=(0, 12)):
        """LoL-style header: gold diamond + gold uppercase label + gold rule."""
        row = tk.Frame(parent, bg=DARK)
        row.pack(fill="x", padx=padx, pady=pady)
        dia = tk.Canvas(row, width=12, height=12, bg=DARK,
                        highlightthickness=0, bd=0)
        dia.create_polygon(6, 0, 12, 6, 6, 12, 0, 6, fill=GOLD, outline=GOLD)
        dia.pack(side="left", padx=(0, 9), pady=(3, 0))
        tk.Label(row, text=text.upper(), bg=DARK, fg=GOLD,
                 font=FONT_SECTION).pack(side="left")
        tk.Frame(row, bg=EDGE_GOLD, height=1).pack(
            side="left", fill="x", expand=True, padx=(14, 0))
        return row

    def _build_dashboard(self, parent):
        self._party_ready = False
        self._run_state   = "disabled"
        pad = tk.Frame(parent, bg=DARK)
        pad.pack(fill="both", expand=True, padx=30, pady=(20, 16))

        # ── Control bar: Start/Stop ─────────────────────────────────────────────
        ctrl = tk.Frame(pad, bg=DARK)
        ctrl.pack(fill="x", pady=(0, 18))
        self._run_btn = HexButton(ctrl, command=self._on_run_click,
                                  width=220, height=46, bg=DARK)
        self._run_btn.pack(side="left")

        # ── ACTIVE AUTOMATIONS — angular cards with pill toggles ───────────────
        self._section_header(pad, "Active Automations")
        grid = tk.Frame(pad, bg=DARK)
        grid.pack(fill="both", expand=True)
        grid.columnconfigure(0, weight=1, uniform="cards")
        grid.columnconfigure(1, weight=1, uniform="cards")
        # Each card is (title, description, toggles). `toggles` is a list of
        # (sub-label, config key): one entry = a plain card (title + toggle +
        # description); two entries = a split card with a labelled toggle per row.
        _auto_items = [
            ("Auto Accept",        "Accept found matches",
             [("", "autoAccept")]),
            ("Auto Pick & Ban",    "Pick and ban from your lists",
             [("Pick", "autoPick"), ("Ban", "autoBan")]),
            ("Auto Pre-Pick",      "Hover your pre-pick",
             [("", "autoPrePick")]),
            ("Auto Runes & Spells", "Import meta on lock-in",
             [("Runes", "autoRunes"), ("Spells", "autoSpells")]),
            ("Auto Item Set",      "Import op.gg item set",
             [("", "autoItems")]),
            ("ARAM",               "Bench swap & reroll from your ARAM list",
             [("Swap", "autoAramSwap"), ("Reroll", "autoAramReroll")]),
            ("Auto Invites",       "Accept friend invites",
             [("", "autoAcceptInvites")]),
        ]
        # Toggles whose wait can be tuned right on the dashboard: toggle config
        # key → (delay config key, slider max seconds). These used to live in
        # Settings → Timings; keep the same config keys and max values.
        _TIMER_META = {
            "autoAccept":  ("acceptDelay",  60),
            "autoPrePick": ("prePickDelay", 60),
            "autoPick":    ("pickDelay",    29),
            "autoBan":     ("banDelay",      8),
        }
        for r in range((len(_auto_items) + 1) // 2):
            grid.rowconfigure(r, weight=1, uniform=f"row{r}")

        def _toggle(parent, subkey):
            on = bool(self.cfg.get(subkey, DEFAULT_CONFIG.get(subkey, True)))
            sw = ToggleSwitch(parent, initial=on, bg=CARD,
                              command=lambda v, k=subkey: self._on_auto_switch(k, v))
            self._auto_switches[subkey] = sw
            return sw

        def _timer_row(parent, subkey):
            cfg_key, max_val = _TIMER_META[subkey]
            secs = round(int(self.cfg.get(cfg_key, DEFAULT_CONFIG.get(cfg_key, 0)))
                         / 1000, 1)
            on = bool(self.cfg.get(subkey, DEFAULT_CONFIG.get(subkey, True)))
            row = tk.Frame(parent, bg=CARD)
            row.pack(fill="x", pady=(6, 0))
            # A clock glyph stands in for a text label — its colour (and the
            # slider's) tracks the toggle above, so the pairing reads as one
            # control instead of two.
            icon = tk.Label(row, text="⏱", bg=CARD, fg=MUTED if on else FAINT,
                            font=FONT_LABEL)
            icon.pack(side="left")
            val_str = tk.StringVar(value=f"{secs:g}s")
            val_lbl = tk.Label(row, textvariable=val_str, bg=CARD,
                               fg=TEXT if on else FAINT,
                               font=FONT_SMALL, width=5, anchor="e")
            val_lbl.pack(side="right")

            def _on_change(v):
                self.cfg[cfg_key] = int(round(v * 1000))
                save_config(self.cfg)
                val_str.set(f"{v:g}s")

            slider = HexSlider(row, value=secs, minv=0, maxv=max_val, step=0.5,
                               command=_on_change, bg=CARD, width=110, enabled=on)
            slider.pack(side="right", padx=(0, 8))
            self._timer_widgets[subkey] = (slider, icon, val_lbl)

        for i, (title, desc, toggles) in enumerate(_auto_items):
            row, col = divmod(i, 2)
            card = HexCard(grid, fill=CARD, border=CARD_BORDER, height=104,
                           autofit=True)
            card.grid(row=row, column=col, sticky="nsew", padx=6, pady=6)
            # Top-anchored (not centred) so every card's title lines up at the
            # same height, regardless of how much content sits below it.
            inner = tk.Frame(card.body, bg=CARD)
            inner.pack(fill="x", padx=18, pady=(18, 18))

            if len(toggles) == 1:
                # Plain card: title (left) + toggle (right edge), description below.
                top = tk.Frame(inner, bg=CARD)
                top.pack(fill="x")
                tk.Label(top, text=title, bg=CARD, fg=TEXT_BRIGHT,
                         font=FONT_TITLE).pack(side="left")
                _toggle(top, toggles[0][1]).pack(side="right")
                if desc:
                    tk.Label(inner, text=desc, bg=CARD, fg=MUTED,
                             font=FONT_LABEL).pack(anchor="w", pady=(5, 0))
                if toggles[0][1] in _TIMER_META:
                    _timer_row(inner, toggles[0][1])
            else:
                # Split card: each labelled toggle shares a row with the card's
                # left-hand text, so the toggles sit exactly where a plain card's
                # toggle does — the first on the title row, the second on the
                # description row.
                left_rows = [(title, FONT_TITLE, TEXT_BRIGHT),
                             (desc or "", FONT_LABEL, MUTED)]
                for idx, (sublabel, subkey) in enumerate(toggles):
                    r_ = tk.Frame(inner, bg=CARD)
                    r_.pack(fill="x", pady=(0 if idx == 0 else 5, 0))
                    ltext, lfont, lfg = (left_rows[idx] if idx < len(left_rows)
                                         else ("", FONT_LABEL, MUTED))
                    tk.Label(r_, text=ltext, bg=CARD, fg=lfg,
                             font=lfont).pack(side="left")
                    _toggle(r_, subkey).pack(side="right")
                    tk.Label(r_, text=sublabel, bg=CARD, fg=MUTED,
                             font=FONT_LABEL).pack(side="right", padx=(0, 8))
                    if subkey in _TIMER_META:
                        _timer_row(inner, subkey)

        self._set_run_state("disabled")

    # ── Builds tab (op.gg champion analysis, diamond+) ──────────────────────────
    _ABILITY_COLORS = {"Q": TEAL, "W": GREEN, "E": GOLD, "R": RED}

    def _build_builds(self, parent):
        # Inline ornamented header + "diamond+" note on the right.
        head = tk.Frame(parent, bg=DARK)
        head.pack(fill="x", padx=30, pady=(14, 8))
        self._build_tier_lbl = tk.Label(head, text="◆  DIAMOND+ · RANKED",
                                        bg=DARK, fg=FAINT, font=FONT_HINT)
        self._build_tier_lbl.pack(side="right", padx=(12, 0), pady=(3, 0))
        dia = tk.Canvas(head, width=12, height=12, bg=DARK,
                        highlightthickness=0, bd=0)
        dia.create_polygon(6, 0, 12, 6, 6, 12, 0, 6, fill=GOLD, outline=GOLD)
        dia.pack(side="left", padx=(0, 9), pady=(3, 0))
        tk.Label(head, text="BUILDS", bg=DARK, fg=GOLD,
                 font=FONT_SECTION).pack(side="left")
        tk.Frame(head, bg=EDGE_GOLD, height=1).pack(
            side="left", fill="x", expand=True, padx=(14, 14))

        # ── Controls: champion search + position tabs + actions ────────────────
        ctl = tk.Frame(parent, bg=DARK)
        ctl.pack(fill="x", padx=30, pady=(0, 8))
        tk.Label(ctl, text="Champion:", bg=DARK, fg=TEXT,
                 font=FONT_SMALL).pack(side="left", padx=(0, 6))
        self._build_champ_var = tk.StringVar()
        bentry = tk.Entry(ctl, textvariable=self._build_champ_var, width=18,
                          bg=FIELD_BG, fg=WHITE, relief="flat", insertbackground=WHITE,
                          font=FONT_SMALL, highlightthickness=1,
                          highlightbackground=EDGE_GOLD, highlightcolor=GOLD)
        bentry.pack(side="left", ipady=3)
        bentry.bind("<Return>", lambda *_: self._build_entry_return())
        tk.Button(ctl, text="Search", bg=BTN_BG, fg=GOLD, activebackground=BTN_HOV,
                  activeforeground=GOLD, relief="flat", cursor="hand2", font=FONT_BTN,
                  padx=12, pady=3, command=self._load_build).pack(side="left", padx=(8, 0))
        tk.Button(ctl, text="⤓ Current pick", bg=BTN_BG, fg=TEXT,
                  activebackground=BTN_HOV, activeforeground=WHITE, relief="flat",
                  cursor="hand2", font=FONT_BTN, padx=12, pady=3,
                  command=self._load_current_pick).pack(side="left", padx=(8, 0))

        # Position tabs
        posrow = tk.Frame(parent, bg=DARK)
        posrow.pack(fill="x", padx=30, pady=(0, 10))
        tk.Label(posrow, text="POSITION", bg=DARK, fg=FAINT,
                 font=FONT_HINT).pack(side="left", padx=(0, 12), pady=(4, 0))
        self._build_pos_var  = tk.StringVar(value="mid")
        self._build_pos_btns = {}
        for label, pos in [("Top", "top"), ("Jungle", "jungle"), ("Mid", "mid"),
                           ("ADC", "adc"), ("Support", "support")]:
            b = tk.Button(posrow, text=label, bg=BTN_BG, fg=TEXT,
                          activebackground=_shade(GOLD, 1.05), relief="flat",
                          cursor="hand2", padx=14, pady=5, font=FONT_BTN,
                          command=lambda p=pos: self._set_build_pos(p))
            b.pack(side="left", padx=(0, 6))
            self._build_pos_btns[pos] = b
        self._set_build_pos("mid")

        # Mode: Ranked (Summoner's Rift, per position) or ARAM (no positions).
        # Follows the lobby during champ select; click to browse the other.
        tk.Label(posrow, text="MODE", bg=DARK, fg=FAINT,
                 font=FONT_HINT).pack(side="left", padx=(22, 12), pady=(4, 0))
        self._build_mode_var  = tk.StringVar(value="ranked")
        self._build_mode_btns = {}
        for label, mode in [("Ranked", "ranked"), ("ARAM", "aram")]:
            b = tk.Button(posrow, text=label, bg=BTN_BG, fg=TEXT,
                          activebackground=_shade(TEAL, 1.05), relief="flat",
                          cursor="hand2", padx=14, pady=5, font=FONT_BTN,
                          command=lambda m=mode: self._set_build_mode(m))
            b.pack(side="left", padx=(0, 6))
            self._build_mode_btns[mode] = b
        self._set_build_mode("ranked")

        # Autocomplete dropdown — floated over the result area with place() (not
        # packed) so showing/hiding it never shoves the build cards up or down.
        self._build_entry = bentry
        self._build_ac = tk.Listbox(parent, bg=PANEL, fg=WHITE, width=22,
                                    selectbackground=GOLD, selectforeground=DARK,
                                    relief="flat", height=6, font=FONT_SMALL,
                                    highlightthickness=1, highlightbackground=EDGE_GOLD)
        self._build_champ_var.trace_add("write", self._build_ac_update)
        self._build_ac.bind("<<ListboxSelect>>", self._build_ac_select)

        # ── Result area (scrollable) ───────────────────────────────────────────
        canvas = tk.Canvas(parent, bg=DARK, highlightthickness=0)
        vsb = tk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        self._build_result = tk.Frame(canvas, bg=DARK)
        win = canvas.create_window((0, 0), window=self._build_result, anchor="nw")
        self._build_result.bind(
            "<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        canvas.bind("<Enter>", lambda e: canvas.bind_all(
            "<MouseWheel>", lambda ev: canvas.yview_scroll(int(-ev.delta / 120), "units")))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))

        self._build_placeholder("Search a champion above, or load your current "
                                "champ-select pick.")

    def _set_build_pos(self, pos):
        self._build_pos_var.set(pos)
        for p, b in self._build_pos_btns.items():
            on = (p == pos)
            b.config(bg=(GOLD if on else BTN_BG), fg=(DARK if on else TEXT))

    def _set_build_mode(self, mode):
        """Ranked vs ARAM on the Builds tab. ARAM has no positions, so the
        position tabs grey out; the header note names the mode."""
        mode = (mode or "ranked").lower()
        if not hasattr(self, "_build_mode_var"):
            return
        self._build_mode_var.set(mode)
        aram = (mode == "aram")
        for m, b in self._build_mode_btns.items():
            on = (m == mode)
            b.config(bg=(TEAL if on else BTN_BG), fg=(DARK if on else TEXT))
        for b in self._build_pos_btns.values():
            b.config(state=("disabled" if aram else "normal"))
        if hasattr(self, "_build_tier_lbl"):
            self._build_tier_lbl.config(
                text=f"◆  DIAMOND+ · {mode.upper().replace('_', ' ')}")

    def _build_ac_update(self, *_):
        if not hasattr(self, "_build_ac"):
            return
        q = self._build_champ_var.get().lower().strip()
        self._build_ac.delete(0, "end")
        if not q:
            self._build_ac.place_forget()
            return
        hits = [n for n in self.ddragon.all_display_names() if q in n.lower()][:6]
        if not hits:
            self._build_ac.place_forget()
            return
        for h in hits:
            self._build_ac.insert("end", "  " + h)
        self._build_ac.configure(height=len(hits))
        # Float just below the entry, overlaying the results.
        self._build_ac.place(in_=self._build_entry, x=0, y=2, rely=1.0)
        tk.Misc.tkraise(self._build_ac)

    def _build_ac_select(self, _evt):
        sel = self._build_ac.curselection()
        if sel:
            self._build_champ_var.set(self._build_ac.get(sel[0]).strip())
            self._build_ac.place_forget()
            self._load_build()

    def _build_entry_return(self):
        """Enter in the champion box: if the suggestion list is showing, load the
        top suggestion; otherwise load whatever was typed."""
        ac = getattr(self, "_build_ac", None)
        if ac is not None and ac.winfo_ismapped() and ac.size() > 0:
            top = ac.get(0).strip()
            self._build_champ_var.set(top)
            ac.place_forget()
            self._load_build(top)
        else:
            self._load_build()

    def _assigned_role_pos(self):
        """The op.gg position for the local player's assigned role in champ
        select, pulled live from the client, or None if not applicable."""
        try:
            if not getattr(self._lcu, "_sess", None):
                return None
            r = self._lcu.get("/lol-champ-select/v1/session")
            if r.status_code != 200:
                return None
            s = r.json()
            cell = s.get("localPlayerCellId")
            for mbr in s.get("myTeam", []):
                if mbr.get("cellId") == cell:
                    assigned = (mbr.get("assignedPosition") or "").lower()
                    return OPGG_POSITION.get(assigned) or None
        except Exception:
            return None
        return None

    def _build_placeholder(self, msg):
        for w in self._build_result.winfo_children():
            w.destroy()
        tk.Label(self._build_result, text=msg, bg=DARK, fg=FAINT,
                 font=FONT_LABEL, wraplength=560, justify="left").pack(
            anchor="w", padx=30, pady=20)

    def _load_current_pick(self):
        pick = self._champ_select_pick()
        if not pick:
            self._build_placeholder("Not in champion select — pick or hover a "
                                    "champion, or search one above.")
            return
        self._auto_load_build(*pick)

    def _load_build(self, champ=None, position=None, mode=None):
        champ = (champ or self._build_champ_var.get()).strip()
        if not champ:
            return
        if hasattr(self, "_build_ac"):
            self._build_ac.place_forget()
        mode = (mode or self._build_mode_var.get() or "ranked").lower()
        self._set_build_mode(mode)
        if mode == "aram":
            position = "aram"            # no positions in ARAM
        else:
            # When importing/loading a build during champ select, reflect the
            # role the client assigned us on the Position indicator (unless the
            # caller already supplied a position, e.g. current pick / hover).
            if position is None:
                position = self._assigned_role_pos()
            position = position or self._build_pos_var.get()
            self._set_build_pos(position)   # keep the indicator in sync with the load
        # Sequence token: if a newer request starts before this fetch returns
        # (e.g. the hovered champion changed), the stale result is discarded.
        self._build_req = getattr(self, "_build_req", 0) + 1
        seq = self._build_req
        self._build_placeholder(
            f"Loading {champ} ({'ARAM' if mode == 'aram' else position}) build from op.gg…")
        threading.Thread(target=self._load_build_worker,
                         args=(champ, position, seq, mode), daemon=True).start()

    def _load_build_worker(self, champ, position, seq=0, mode="ranked"):
        data = self._fetch_build(champ, position, mode=mode)
        # Warm the summoner-spell and item icon disk caches off the main thread
        # so the render (and the overlay) can build PhotoImages from local
        # files without any network.
        for combo in (data or {}).get("combos", []):
            for sid in combo.get("spell_ids", []):
                self.ddragon.spell_icon_file(sid)
        for sid in (data or {}).get("spell_ids", []):
            self.ddragon.spell_icon_file(sid)
        for iid in (data or {}).get("item_ids_all", []):
            self.ddragon.item_icon_file(iid)
        def _apply():
            if seq == getattr(self, "_build_req", seq):
                self._render_build(data)
        self.after(0, _apply)

    def _spell_photo(self, sid, size=22):
        """A cached Tk PhotoImage for a summoner spell icon, or None. Reads the
        already-cached PNG (warmed by _load_build_worker); must run on the main
        thread because PhotoImage creation is Tk-thread-only."""
        key = (int(sid), size)
        if key in self._spell_icons:
            return self._spell_icons[key]
        try:
            from PIL import Image, ImageTk
            path = self.ddragon.spell_icon_file(sid)
            if not path:
                return None
            im = Image.open(path).convert("RGBA").resize((size, size), Image.LANCZOS)
            photo = ImageTk.PhotoImage(im)
            self._spell_icons[key] = photo
            return photo
        except Exception:
            return None

    def _item_photo(self, iid, size=30):
        """A cached Tk PhotoImage for an item icon, or None. Reads the cached
        PNG (warmed by _load_build_worker); main thread only."""
        try:
            key = (int(iid), size)
        except (TypeError, ValueError):
            return None
        if key in self._item_icons:
            return self._item_icons[key]
        try:
            from PIL import Image, ImageTk
            path = self.ddragon.item_icon_file(iid)
            if not path:
                return None
            im = Image.open(path).convert("RGBA").resize((size, size), Image.LANCZOS)
            photo = ImageTk.PhotoImage(im)
            self._item_icons[key] = photo
            return photo
        except Exception:
            return None

    def _ability_badges(self, parent, letters, sep):
        row = tk.Frame(parent, bg=CARD)
        for i, a in enumerate(letters):
            if i:
                tk.Label(row, text=sep, bg=CARD, fg=FAINT,
                         font=FONT_SMALL).pack(side="left", padx=2)
            tk.Label(row, text=a, bg=CARD,
                     fg=self._ABILITY_COLORS.get(a, TEXT),
                     font=("Segoe UI", 11, "bold")).pack(side="left")
        return row

    def _render_build(self, data):
        for w in self._build_result.winfo_children():
            w.destroy()
        self._build_data = data
        if getattr(self, "_build_overlay", None) is not None:
            self._build_overlay.set_data(data)
        if not data or data.get("error"):
            tk.Label(self._build_result,
                     text=(data or {}).get("error", "No build data."),
                     bg=DARK, fg=RED, font=FONT_LABEL, wraplength=560,
                     justify="left").pack(anchor="w", padx=30, pady=20)
            return

        pad = tk.Frame(self._build_result, bg=DARK)
        pad.pack(fill="x", padx=30, pady=(4, 12))

        def card(host, title):
            self._section_header(host, title, pady=(10, 6))
            c = HexCard(host, fill=CARD, border=CARD_BORDER, autofit=True)
            c.pack(fill="x")
            inner = tk.Frame(c.body, bg=CARD)
            inner.pack(fill="both", expand=True, padx=14, pady=9)
            return inner

        def kv(parent, label, value, value_fg=TEXT_BRIGHT, wrap=460):
            r = tk.Frame(parent, bg=CARD)
            r.pack(fill="x", pady=1)
            tk.Label(r, text=label, bg=CARD, fg=MUTED, font=FONT_SMALL,
                     width=11, anchor="w").pack(side="left")
            tk.Label(r, text=value, bg=CARD, fg=value_fg, font=FONT_LABEL,
                     anchor="w", justify="left", wraplength=wrap).pack(
                side="left", fill="x", expand=True)
            return r

        # ── Champion / role heading ────────────────────────────────────────────
        self._section_header(pad, f"{data['champion']} · {data['position'].upper()}",
                             pady=(10, 6))

        # ── Runes + spells: up to 3 popular combos, each applies to the client ─
        rn = card(pad, "Runes & Spells")
        combos = data.get("combos") or []
        if combos:
            tk.Label(rn, text="Choose a combo to push its runes & summoner "
                     "spells to your client:", bg=CARD, fg=MUTED,
                     font=FONT_SMALL).pack(anchor="w", pady=(0, 2))
            for combo in combos:
                self._render_combo_row(rn, combo)
            self._build_combo_status = tk.Label(
                rn, text="", bg=CARD, fg=MUTED, font=FONT_SMALL,
                anchor="w", justify="left", wraplength=560)
            self._build_combo_status.pack(anchor="w", pady=(4, 0))
        else:
            # Fallback: op.gg gave a single set (no combo IDs) — show it read-only.
            self._build_combo_status = None
            if data.get("rune_primary"):
                kv(rn, data.get("rune_primary_page", "Primary"),
                   " · ".join(data["rune_primary"]), TEAL)
            if data.get("rune_secondary"):
                kv(rn, data.get("rune_secondary_page", "Secondary"),
                   " · ".join(data["rune_secondary"]), MUTED)
            if data.get("spells"):
                kv(rn, "Spells", "  +  ".join(data["spells"]), GOLD)

        # ── Build + Ability order side by side (use the horizontal space) ──────
        cols = tk.Frame(pad, bg=DARK)
        cols.pack(fill="x")
        colA = tk.Frame(cols, bg=DARK)
        colA.pack(side="left", fill="both", expand=True, padx=(0, 10))
        colB = tk.Frame(cols, bg=DARK)
        colB.pack(side="left", fill="both", expand=True)

        it = card(colA, "Build")
        if data.get("starter"):
            kv(it, "Starting", ", ".join(data["starter"]), wrap=210)
        if data.get("core"):
            kv(it, "Core", "  →  ".join(data["core"]), GOLD, wrap=210)
        if data.get("boots"):
            kv(it, "Boots", ", ".join(data["boots"]), wrap=210)
        if data.get("situational"):
            kv(it, "Situational", ", ".join(data["situational"]), MUTED, wrap=210)

        sk = card(colB, "Ability Order")
        order = data.get("skill_order") or []
        maxo  = data.get("max_order") or []
        if order:
            r = tk.Frame(sk, bg=CARD); r.pack(fill="x", pady=1)
            tk.Label(r, text="Levels 1-3", bg=CARD, fg=MUTED, font=FONT_SMALL,
                     width=11, anchor="w").pack(side="left")
            self._ability_badges(r, order[:3], "→").pack(side="left")
        if maxo:
            r = tk.Frame(sk, bg=CARD); r.pack(fill="x", pady=1)
            tk.Label(r, text="Level 4+ max", bg=CARD, fg=MUTED, font=FONT_SMALL,
                     width=11, anchor="w").pack(side="left")
            self._ability_badges(r, maxo, ">").pack(side="left")
        if order:
            tk.Label(sk, text="Full order", bg=CARD, fg=MUTED, font=FONT_SMALL,
                     anchor="w").pack(anchor="w", pady=(6, 0))
            grid = tk.Frame(sk, bg=CARD); grid.pack(anchor="w", pady=(2, 0))
            for i, a in enumerate(order):
                col = tk.Frame(grid, bg=CARD)
                col.grid(row=0, column=i, padx=1)
                tk.Label(col, text=a, bg=CARD,
                         fg=self._ABILITY_COLORS.get(a, TEXT),
                         font=("Segoe UI", 10, "bold")).pack()
                tk.Label(col, text=str(i + 1), bg=CARD, fg=FAINT,
                         font=("Segoe UI", 7)).pack()

    def _render_combo_row(self, parent, combo):
        """One selectable spell + rune-page combo with an Apply button."""
        row = tk.Frame(parent, bg=CARD)
        row.pack(fill="x", pady=(2, 2))

        tk.Button(row, text="Apply", bg=BTN_BG, fg=GOLD, activebackground=BTN_HOV,
                  activeforeground=GOLD, relief="flat", cursor="hand2", font=FONT_BTN,
                  padx=12, pady=4,
                  command=lambda c=combo: self._apply_combo(c)).pack(
            side="left", padx=(0, 10))

        # Summoner-spell icons to the right of the build (fall back to names).
        spells = tk.Frame(row, bg=CARD)
        spells.pack(side="right", padx=(8, 2))
        for sid in combo.get("spell_ids", []):
            photo = self._spell_photo(sid)
            if photo is not None:
                sl = tk.Label(spells, image=photo, bg=CARD, bd=0)
                sl.image = photo   # keep a reference so Tk won't GC it
                sl.pack(side="left", padx=1)
            else:
                tk.Label(spells, text=_spell_name(sid), bg=CARD, fg=TEXT_BRIGHT,
                         font=FONT_SMALL).pack(side="left", padx=2)

        info = tk.Frame(row, bg=CARD)
        info.pack(side="left", fill="x", expand=True)

        # Header line: tier label · pick-rate (spells shown as icons at right)
        head = tk.Frame(info, bg=CARD)
        head.pack(fill="x", anchor="w")
        tk.Label(head, text=combo.get("label", ""), bg=CARD, fg=GOLD,
                 font=FONT_BTN).pack(side="left")
        pr = combo.get("pick_rate")
        if isinstance(pr, (int, float)):
            tk.Label(head, text=f"· {round(pr*100)}%", bg=CARD, fg=FAINT,
                     font=FONT_HINT).pack(side="left", padx=(6, 0))

        # Detail line: keystone + the two rune pages (compact, one line — the
        # spells in the header plus the keystone are what distinguish combos).
        prim = (combo.get("primary_rune_names") or [])
        keystone = prim[0] if prim else ""
        pages = "  +  ".join(p for p in (combo.get("primary_page_name", ""),
                                         combo.get("secondary_page_name", "")) if p)
        detail = tk.Frame(info, bg=CARD)
        detail.pack(fill="x", anchor="w")
        if keystone:
            tk.Label(detail, text=keystone, bg=CARD, fg=TEAL,
                     font=FONT_SMALL).pack(side="left")
        if pages:
            tk.Label(detail, text=("· " if keystone else "") + pages, bg=CARD,
                     fg=MUTED, font=FONT_SMALL).pack(side="left", padx=(6, 0))

    def _set_combo_status(self, text, color):
        lbl = getattr(self, "_build_combo_status", None)
        if lbl is not None:
            try:
                if lbl.winfo_exists():
                    lbl.config(text=text, fg=color)
            except tk.TclError:
                pass

    def _apply_combo(self, combo):
        """Push the chosen combo's runes + summoner spells to the League client."""
        if not getattr(self._lcu, "_sess", None):
            self._set_combo_status("Open the League client first to apply this.", RED)
            return
        self._set_combo_status("Applying runes & summoner spells…", MUTED)
        threading.Thread(target=self._apply_combo_worker,
                         args=(combo,), daemon=True).start()

    def _apply_rune_page(self, name, prim, sub, perks):
        """Put the rune page in the client and make it current, overwriting a
        page this tool made before and freeing a slot if the client is full."""
        return self._engine._write_rune_page(name, prim, sub, perks,
                                             ours=("op.gg:", "Auto:"))

    def _apply_combo_worker(self, combo):
        champ = (self._build_champ_var.get() or "Build").strip()
        runes_ok = spells_in_champ_select = False
        try:
            perks = (combo.get("primary_rune_ids", [])
                     + combo.get("secondary_rune_ids", [])
                     + combo.get("stat_mod_ids", []))
            if combo.get("primary_page_id") and combo.get("secondary_page_id") \
                    and len(perks) >= 6:
                rp = self._apply_rune_page(f"op.gg: {champ}",
                                           combo["primary_page_id"],
                                           combo["secondary_page_id"], perks)
                runes_ok = getattr(rp, "status_code", 0) in (200, 201, 204)

            sids = _order_spells(combo.get("spell_ids", []), self.cfg)
            spells_status = None
            if len(sids) == 2:
                rs = self._lcu.patch("/lol-champ-select/v1/session/my-selection",
                                     {"spell1Id": int(sids[0]), "spell2Id": int(sids[1])})
                spells_status = getattr(rs, "status_code", 0)
                spells_in_champ_select = spells_status in (200, 204)
        except Exception as e:
            self.after(0, lambda e=e: self._set_combo_status(f"Apply failed: {e}", RED))
            return

        if runes_ok and spells_in_champ_select:
            msg, col = "Applied runes + summoner spells ✓", GREEN
        elif runes_ok:
            # Spells only stick during champ select.
            msg = ("Runes applied ✓  —  summoner spells will apply when you're in "
                   "champ select.")
            col = GOLD
        elif spells_in_champ_select:
            msg, col = "Summoner spells applied ✓ (runes page couldn't be created).", GOLD
        else:
            msg, col = "Couldn't apply — is the League client connected?", RED
        self.after(0, lambda: self._set_combo_status(msg, col))

    def _build_log(self, parent):
        wrap = tk.Frame(parent, bg=DARK)
        wrap.pack(fill="both", expand=True, padx=30, pady=(20, 16))
        self._section_header(wrap, "Logs")
        # Row with a shortcut to the detailed debug log file on disk.
        tools = tk.Frame(wrap, bg=DARK)
        tools.pack(fill="x", pady=(0, 6))
        tk.Label(tools, text="Detailed diagnostics are written to debug.log.",
                 bg=DARK, fg=MUTED, font=FONT_SMALL).pack(side="left")
        tk.Button(tools, text="Open Debug Log", bg=BTN_BG, fg=GOLD,
                  activebackground=BTN_HOV, activeforeground=GOLD, relief="flat",
                  cursor="hand2", font=FONT_BTN, padx=12, pady=3,
                  command=self._open_debug_log).pack(side="right")
        # Gold-outlined console panel for consistency with the cards.
        border = tk.Frame(wrap, bg=CARD_BORDER)
        border.pack(fill="both", expand=True)
        self._log_box = scrolledtext.ScrolledText(
            border, height=10, width=72,
            bg=CARD, fg="#aab0b8",
            font=FONT_MONO, relief="flat", bd=0,
            state="disabled", wrap="word",
            insertbackground=WHITE, padx=10, pady=8)
        self._log_box.pack(fill="both", expand=True, padx=1, pady=1)

    def _open_debug_log(self):
        """Open the on-disk debug.log in the default text viewer."""
        try:
            _DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
            if not _DEBUG_LOG.exists():
                _DEBUG_LOG.write_text("", encoding="utf-8")
            os.startfile(str(_DEBUG_LOG))   # noqa: Windows-only, matches this app
            self.log(f"Opened debug log: {_DEBUG_LOG}")
        except Exception as e:
            self.log(f"Couldn't open debug log ({_DEBUG_LOG}): {e}")

    def _build_settings(self, parent):
        # Save bar pinned to the bottom, above a gold rule.
        savebar = tk.Frame(parent, bg=DARK)
        savebar.pack(side="bottom", fill="x", padx=24, pady=(8, 12))
        tk.Button(savebar, text="Save Config",
                  bg=GOLD, fg=DARK, activebackground=_shade(GOLD, 1.1),
                  relief="flat", cursor="hand2", padx=20, pady=6,
                  font=FONT_BTN, command=self._save).pack(side="right")
        tk.Frame(parent, bg=EDGE_GOLD, height=1).pack(side="bottom", fill="x")

        # Scrollable body so settings stay reachable in a small window.
        canvas = tk.Canvas(parent, bg=DARK, highlightthickness=0)
        vsb = tk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        body = tk.Frame(canvas, bg=DARK)
        win = canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>",
                  lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(win, width=e.width))
        def _wheel(e):
            canvas.yview_scroll(int(-e.delta / 120), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _wheel))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))

        # Helper — ornamented header + chamfered card; returns the CARD-bg body.
        def _section(title, first=False):
            self._section_header(body, title, padx=24,
                                 pady=((16 if first else 18), 8))
            card = HexCard(body, fill=CARD, border=CARD_BORDER, autofit=True)
            card.pack(fill="x", padx=24)
            inner = tk.Frame(card.body, bg=CARD)
            inner.pack(fill="both", expand=True, padx=16, pady=14)
            return inner

        # Helper — checkbox on a card surface.
        def _check(parent, text, var, cmd):
            return tk.Checkbutton(
                parent, text=text, variable=var, bg=CARD, fg=TEXT,
                activebackground=CARD, activeforeground=TEXT, selectcolor=PANEL,
                font=FONT_SMALL, anchor="w", command=cmd)

        # Helper — labelled row (label left, widget right).
        def _row(parent, label_text):
            r = tk.Frame(parent, bg=CARD)
            r.pack(anchor="w", pady=(8, 0))
            tk.Label(r, text=label_text, bg=CARD, fg=TEXT,
                     font=FONT_SMALL).pack(side="left")
            return r

        # Helper — hint text below a control.
        def _hint(parent, text):
            tk.Label(parent, text=text, bg=CARD, fg=FAINT,
                     font=FONT_HINT).pack(anchor="w", pady=(5, 0))

        # Helper — recessed entry field (clearly visible on a card).
        def _entry(parent, var, width):
            return tk.Entry(parent, textvariable=var, width=width, bg=FIELD_BG,
                            fg=WHITE, relief="flat", insertbackground=WHITE,
                            font=FONT_SMALL, highlightthickness=1,
                            highlightbackground=EDGE_GOLD, highlightcolor=GOLD)

        # Helper — secondary button (visible on the card surface).
        def _sbtn(parent, text, cmd):
            return tk.Button(parent, text=text, bg=BTN_BG, fg=TEXT,
                             activebackground=BTN_HOV, relief="flat",
                             cursor="hand2", padx=12, pady=4, font=FONT_BTN,
                             command=cmd)

        # Helper — a smaller heading inside a card, under a thin rule.
        def _sub(parent, text):
            tk.Frame(parent, bg=CARD_BORDER, height=1).pack(fill="x", pady=(16, 8))
            tk.Label(parent, text=text, bg=CARD, fg=GOLD,
                     font=FONT_BTN).pack(anchor="w")

        # Cards follow a match: lobby → champ select → in game → app.

        # ── Party Ready-Up ──────────────────────────────────────────────────────────
        s = _section('Party Ready-Up', first=True)

        self._ready_up_var = tk.BooleanVar(
            value=bool(self.cfg.get("readyUpEnabled", True)))
        _check(s, "Use party ready-up", self._ready_up_var,
               self._on_ready_up_toggle).pack(anchor="w")

        relay_row = _row(s, "Relay URL:")
        self._relay_var = tk.StringVar(value=str(self.cfg.get("relayUrl", "") or ""))
        self._relay_var.trace_add(
            "write",
            lambda *a: self.cfg.__setitem__("relayUrl", self._relay_var.get().strip()))
        relay_entry = _entry(relay_row, self._relay_var, 36)
        relay_entry.pack(side="left", padx=(8, 0))

        def _persist_relay(*_):
            self.cfg["relayUrl"] = self._relay_var.get().strip()
            save_config(self.cfg)
            self.log("Relay URL saved.")
        relay_entry.bind("<FocusOut>", _persist_relay)
        relay_entry.bind("<Return>",  _persist_relay)
        _hint(s, "e.g. http://your-server-ip:8777  (same for everyone in the party)")
        _sub(s, "Ready-up button")
        self._overlay_enabled_var = tk.BooleanVar(
            value=bool(self.cfg.get("overlayEnabled", True)))
        _check(s, "Show the ready-up button over the League client", self._overlay_enabled_var,
               lambda: (
                   self.cfg.__setitem__(
                       "overlayEnabled", self._overlay_enabled_var.get()),
                   save_config(self.cfg),
               )).pack(anchor="w")

        kb_row = _row(s, "Toggle keybind:")
        self._kb_btn = self._make_keybind_button(kb_row, "overlayToggleKey")
        self._kb_btn.pack(side="left", padx=(8, 0))

        _sbtn(s, "Reset button position", self._reset_overlay_pos).pack(
            anchor="w", pady=(10, 0))
        _sub(s, "Reminder sound")
        self._neeko_sound_var = tk.BooleanVar(
            value=bool(self.cfg.get("neekoSoundEnabled", True)))
        _check(s, "Neeko's friendly ready-up reminder", self._neeko_sound_var,
               lambda: (
                   self.cfg.__setitem__("neekoSoundEnabled",
                                        self._neeko_sound_var.get()),
                   save_config(self.cfg),
               )).pack(anchor="w")
        _hint(s, "Plays after 30 s when all other tool users in your party are ready")

        vol_row = _row(s, "Volume:")
        self._neeko_vol_var = tk.IntVar(
            value=int(self.cfg.get("neekoSoundVolume", 80)))
        pct_str = tk.StringVar(value=f"{self._neeko_vol_var.get()}%")

        def _on_vol_change(val):
            self._neeko_vol_var.set(val)
            pct_str.set(f"{val}%")
            self.cfg["neekoSoundVolume"] = val
            save_config(self.cfg)

        HexSlider(vol_row, value=self._neeko_vol_var.get(),
                  command=_on_vol_change, bg=CARD).pack(side="left", padx=(8, 0))
        tk.Label(vol_row, textvariable=pct_str, bg=CARD, fg=TEXT,
                 font=FONT_SMALL, width=4, anchor="w").pack(
            side="left", padx=(6, 0))
        tk.Button(vol_row, text="🔊", bg=BTN_BG, fg=TEXT,
                  relief="flat", cursor="hand2", padx=6, pady=1,
                  activebackground=BTN_HOV, font=FONT_LABEL,
                  command=lambda: _play_sound(
                      READY_SOUND,
                      max(0, min(100, self._neeko_vol_var.get())) / 100.0,
                  )).pack(side="left", padx=(8, 0))

        # ── Auto-Accept Invites ─────────────────────────────────────────────────────
        s = _section('Auto-Accept Invites')

        self._invite_var = tk.BooleanVar(
            value=bool(self.cfg.get("autoAcceptInvites", False)))
        _check(s, "Accept lobby invites from friends", self._invite_var,
               lambda: self.cfg.__setitem__(
                   "autoAcceptInvites", self._invite_var.get())).pack(anchor="w")

        wl_row = _row(s, "Friends only:")
        whitelist_str = ", ".join(self.cfg.get("inviteWhitelist", []))
        self._invite_whitelist_var = tk.StringVar(value=whitelist_str)
        wl_entry = _entry(wl_row, self._invite_whitelist_var, 36)
        wl_entry.pack(side="left", padx=(8, 0))

        def _persist_whitelist(*_):
            raw = self._invite_whitelist_var.get()
            self.cfg["inviteWhitelist"] = [n.strip() for n in raw.split(",")
                                           if n.strip()]
            save_config(self.cfg)
        wl_entry.bind("<FocusOut>", _persist_whitelist)
        wl_entry.bind("<Return>",   _persist_whitelist)
        _hint(s, "Comma-separated  ·  leave blank to accept from any friend")

        # Tooltip on the whitelist entry showing the name#tag format.
        _tip = [None]
        def _tip_show(e):
            x = wl_entry.winfo_rootx()
            y = wl_entry.winfo_rooty() + wl_entry.winfo_height() + 4
            w = tk.Toplevel(wl_entry)
            w.wm_overrideredirect(True)
            w.wm_geometry(f"+{x}+{y}")
            tk.Label(w,
                     text="Format: SummonerName#TagLine\n"
                          "e.g.  CoolPlayer#NA1, FriendName#EUW",
                     bg=TIP_BG, fg=TEXT, font=FONT_HINT,
                     padx=8, pady=5, justify="left",
                     relief="solid", borderwidth=1).pack()
            _tip[0] = w
        def _tip_hide(e):
            if _tip[0]:
                _tip[0].destroy()
                _tip[0] = None
        wl_entry.bind("<Enter>", _tip_show)
        wl_entry.bind("<Leave>", _tip_hide)

        # ── Champ Select ────────────────────────────────────────────────────────────
        s = _section('Champ Select')

        self._ban_scouting_var = tk.BooleanVar(
            value=bool(self.cfg.get("autoBanScouting", True)))
        _check(s, "Ranked 5s: auto-ban from scouting", self._ban_scouting_var,
               lambda: (
                   self.cfg.__setitem__("autoBanScouting",
                                        self._ban_scouting_var.get()),
                   save_config(self.cfg),
               )).pack(anchor="w")
        _hint(s, "Ranked 5s shows the enemy team, so Auto Ban takes the Scouting "
                 "tab's top ban suggestion first (skipping champions already locked), "
                 "then your ban lists. Needs Auto Ban on.")
        _sub(s, "Summoner spell keys")
        labels = ["Any"] + [n for _, n in SPELL_KEY_CHOICES]
        id_to_label = {sid: n for sid, n in SPELL_KEY_CHOICES}
        self._spell_key_vars = {}
        for key in ("D", "F"):
            row = _row(s, f"{key} key:")
            cur = int(self.cfg.get(f"spellKey{key}") or 0)
            var = tk.StringVar(value=id_to_label.get(_SPELL_SAME.get(cur, cur), "Any"))
            self._spell_key_vars[key] = var
            om = tk.OptionMenu(row, var, *labels,
                               command=lambda v, k=key: self._set_spell_key(k, v))
            om.config(bg=BTN_BG, fg=WHITE, activebackground=BTN_HOV,
                      activeforeground=WHITE, relief="flat", highlightthickness=0,
                      font=FONT_BTN, width=10, cursor="hand2", bd=0)
            om["menu"].config(bg=PANEL, fg=WHITE, activebackground=GOLD,
                              activeforeground=DARK, font=FONT_SMALL, bd=0)
            om.pack(side="left", padx=(8, 0))
        _hint(s, "When an imported spell pair includes the spell you pick, it lands "
                 "on that key. It never changes which two spells you get.")

        # ── Build Overlay ───────────────────────────────────────────────────────────
        s = _section('Build Overlay')

        self._build_overlay_var = tk.BooleanVar(value=False)
        _check(s, "Show the build overlay now", self._build_overlay_var,
               lambda: self._set_build_overlay_visible(
                   self._build_overlay_var.get())).pack(anchor="w")
        _hint(s, "The recommended build path for the champion loaded on the "
                 "Builds tab (ranked or ARAM), floating over the client and the "
                 "game. Drag it anywhere; hover an item for its name.")

        bkb_row = _row(s, "Toggle keybind:")
        self._build_kb_btn = self._make_keybind_button(bkb_row, "buildOverlayKey")
        self._build_kb_btn.pack(side="left", padx=(8, 0))

        self._build_auto_var = tk.BooleanVar(
            value=bool(self.cfg.get("buildOverlayAutoShow", False)))
        _check(s, "Pop up automatically when the game starts",
               self._build_auto_var,
               lambda: (
                   self.cfg.__setitem__("buildOverlayAutoShow",
                                        self._build_auto_var.get()),
                   save_config(self.cfg),
               )).pack(anchor="w", pady=(8, 0))
        _sbtn(s, "Reset build overlay position",
              self._reset_build_overlay_pos).pack(anchor="w", pady=(10, 0))
        _hint(s, "In-game it needs Borderless or Windowed mode — exclusive "
                 "Fullscreen hides every overlay.")

        # ── Item Shop ───────────────────────────────────────────────────────────────
        s = _section('Item Shop')
        self._shop_fix_var = tk.BooleanVar(
            value=bool(self.cfg.get("fixShopItemSets", True)))
        _check(s, "Fix cut-off Item Sets (keep League's shop at its default size)",
               self._shop_fix_var,
               lambda: (
                   self.cfg.__setitem__("fixShopItemSets", self._shop_fix_var.get()),
                   save_config(self.cfg),
               )).pack(anchor="w")
        _hint(s, "A resized shop makes League draw the Item Sets tab cut off and "
                 "scrolled, with clicks off target. While the client is open (not in "
                 "a game) this clears the saved shop size; it syncs to your account.")
        self._shop_tab_var = tk.BooleanVar(
            value=bool(self.cfg.get("shopOpenItemSets", True)))
        _check(s, "Open the shop on Item Sets (the op.gg set for your champion)",
               self._shop_tab_var,
               lambda: (
                   self.cfg.__setitem__("shopOpenItemSets", self._shop_tab_var.get()),
                   save_config(self.cfg),
               )).pack(anchor="w", pady=(8, 0))

        # ── Gold Difference ─────────────────────────────────────────────────────────
        s = _section('Gold Difference')
        self._gold_diff_var = tk.BooleanVar(
            value=bool(self.cfg.get("goldDiffEnabled", True)))
        _check(s, "Gold overlay on the scoreboard (on/off)",
               self._gold_diff_var,
               lambda: self._set_gold_overlay(self._gold_diff_var.get())).pack(anchor="w")
        _hint(s, "Hold the scoreboard key in game: a badge in each lane row points "
                 "at whoever has spent more on items (consumables don't count) — "
                 "teal is good for your team, red is bad. The team total sits under "
                 "the kill counter. Also in the tray icon's menu.")
        gkb_row = _row(s, "Scoreboard key:")
        self._gold_kb_btn = self._make_keybind_button(gkb_row, "goldDiffKey")
        self._gold_kb_btn.pack(side="left", padx=(8, 0))

        def _gold_menu(label, cfg_key, choices, cast=str):
            row = _row(s, label)
            names = [n for n, _v in choices]
            cur = self.cfg.get(cfg_key)
            var = tk.StringVar(value=next((n for n, v in choices if v == cur), names[0]))

            def _set(name):
                self.cfg[cfg_key] = cast(dict(choices)[name])
                save_config(self.cfg)
            om = tk.OptionMenu(row, var, *names, command=_set)
            om.config(bg=BTN_BG, fg=WHITE, activebackground=BTN_HOV,
                      activeforeground=WHITE, relief="flat", highlightthickness=0,
                      font=FONT_BTN, width=18, cursor="hand2", bd=0)
            om["menu"].config(bg=PANEL, fg=WHITE, activebackground=GOLD,
                              activeforeground=DARK, font=FONT_SMALL, bd=0)
            om.pack(side="left", padx=(8, 0))
            return var

        self._gold_size_var = _gold_menu(
            "Size:", "goldDiffSize",
            [("Normal", 1.0), ("Small", 0.85), ("Large", 1.2)], float)

        def _gold_refind():
            self.cfg["goldDiffBoards"] = {}
            save_config(self.cfg)
        _sbtn(s, "Find the scoreboard again", _gold_refind).pack(anchor="w", pady=(10, 0))
        _hint(s, "Use after changing the HUD scale. Needs Borderless or Windowed mode.")

        # ── App ─────────────────────────────────────────────────────────────────────
        s = _section('App')

        self._startup_var = tk.BooleanVar(value=self._startup_enabled())
        _check(s, "Launch at Windows startup (minimised to tray)",
               self._startup_var,
               lambda: self._set_startup(self._startup_var.get())).pack(anchor="w")
        _hint(s, "Runs quietly in the tray and auto-connects when League opens")
        upd_row = tk.Frame(s, bg=CARD)
        upd_row.pack(anchor="w", pady=(10, 0))
        _sbtn(upd_row, "Check for Updates",
              self._manual_update_check).pack(side="left")
        tk.Label(upd_row, text=f"Current version:  v{APP_VERSION}",
                 bg=CARD, fg=FAINT,
                 font=FONT_HINT).pack(side="left", padx=(12, 0))
        _sub(s, "Stream Deck API")
        api_row = _row(s, "Port:")
        self._api_port_var = tk.StringVar(
            value=str(self.cfg.get("localApiPort", 8778)))
        api_port_entry = _entry(api_row, self._api_port_var, 8)
        api_port_entry.pack(side="left", padx=(8, 0))

        def _persist_api_port(*_):
            try:
                p = int(self._api_port_var.get())
            except ValueError:
                return
            self.cfg["localApiPort"] = p
            save_config(self.cfg)
            self.log(f"Stream Deck API port saved to {p} — restart to apply.")
        api_port_entry.bind("<FocusOut>", _persist_api_port)
        api_port_entry.bind("<Return>",   _persist_api_port)
        _api_port_now = self.cfg.get("localApiPort", 8778)
        _hint(s, (f"GET http://127.0.0.1:{_api_port_now}/ready-up"
                  f"  ·  /accept  ·  /build-overlay  ·  /status  ·  0 = disabled"))

        # Bottom breathing room so the last card isn't flush with the save bar.
        tk.Frame(body, bg=DARK, height=18).pack(fill="x")

    # ── Auto-connect watcher ──────────────────────────────────────────────────
    def _ping_host(self):
        """Resolve the regional Riot host from the client (cached)."""
        host = getattr(self, "_cached_ping_host", None)
        if host:
            return host
        host = DEFAULT_PING_HOST
        try:
            if self._connected:
                r = self._lcu.get("/riotclient/region-locale")
                if r.status_code == 200:
                    wr = str(r.json().get("webRegion", "")).lower()
                    host = REGION_HOST.get(wr, DEFAULT_PING_HOST)
                    self._cached_ping_host = host   # cache only once we know region
        except Exception:
            pass
        return host

    def _set_ping(self, text, fg):
        lbl = getattr(self, "_lbl_ping", None)
        if lbl:
            lbl.config(text=text, fg=fg)

    def _watch_ping(self):
        """Background thread: real ICMP ping to the regional Riot host, averaged
        over a few samples and smoothed, shown colour-coded in the header."""
        ema = None  # exponential moving average for a steady readout
        self._ping_val  = None
        self._ping_hist = []   # [(monotonic, ms_or_None)]  rolling 60 s
        while True:
            host = self._ping_host()
            ms = self._icmp_ms(host)
            now = time.monotonic()
            if ms is None:
                ema = None
                self._ping_val = None
                self._ping_hist.append((now, None))
                self.after(0, lambda: self._set_ping("● Ping: —", MUTED))
            else:
                ema = ms if ema is None else (0.8 * ema + 0.2 * ms)
                val = max(1, int(round(ema)))   # never show the impossible 0
                self._ping_val = val
                raw = max(1, int(round(ms)))    # raw single-probe for graph
                self._ping_hist.append((now, raw))
                fg  = GREEN if val < 60 else (GOLD if val < 120 else RED)
                self.after(0, lambda v=val, c=fg: self._set_ping(f"● Ping: {v} ms", c))
            # Prune to last 60 s
            cutoff = now - 60
            self._ping_hist = [(t, v) for t, v in self._ping_hist if t >= cutoff]
            time.sleep(3)

    @staticmethod
    def _icmp_ms(host):
        """Average ICMP round-trip (ms) over 4 pings, or None if unreachable."""
        try:
            out = subprocess.run(
                ["ping", "-n", "1", "-w", "900", host],
                capture_output=True, text=True, timeout=3,
                creationflags=0x08000000,   # CREATE_NO_WINDOW
            ).stdout
            times = [int(t) for t in _re.findall(r"time[=<](\d+)\s*ms", out)]
            times = [t for t in times if t >= 1]   # drop sub-ms (local) artifacts
            if times:
                return sum(times) / len(times)
        except Exception:
            pass
        return None

    def _watch_relay(self):
        """Background thread: ping the ready-up relay and reflect its status in
        the header bubble (not set / connected / offline)."""
        self._relay_connected = False
        while True:
            if not self.cfg.get("readyUpEnabled", True):
                self._relay_connected = False
                self.after(0, lambda: self._lbl_relay.config(
                    text="● Relay: disabled", fg=MUTED))
                time.sleep(5)
                continue
            url = (self.cfg.get("relayUrl") or "").strip().rstrip("/")
            if not url:
                self._relay_connected = False
                self.after(0, lambda: self._lbl_relay.config(
                    text="● Relay: not set", fg=MUTED))
            else:
                ok = False
                try:
                    ok = requests.get(f"{url}/ping", timeout=4).status_code == 200
                except Exception:
                    ok = False
                self._relay_connected = ok
                if ok:
                    self.after(0, lambda: self._lbl_relay.config(
                        text="● Relay: connected", fg=GREEN))
                else:
                    self.after(0, lambda: self._lbl_relay.config(
                        text="● Relay: offline", fg=RED))
            time.sleep(5)

    def _watch_for_client(self):
        """Background thread: polls every 3 s for LeagueClientUx and
        connects automatically when it appears, then detects when it closes."""
        POLL = 3  # seconds between checks
        while True:
            try:
                if not self._connected:
                    # Try to connect each poll until we succeed
                    if self._lcu.connect() and self._lcu.ping():
                        self._connected = True
                        self.after(0, self._on_connected)
                else:
                    # Already connected — check client is still alive
                    if not self._lcu.ping():
                        self._connected = False
                        self.after(0, self._on_disconnected)
            except Exception:
                if self._connected:
                    self._connected = False
                    self.after(0, self._on_disconnected)
            time.sleep(POLL)

    # ── Controls ──────────────────────────────────────────────────────────────
    def _set_run_state(self, state):
        """Drive the single hextech Start/Stop button.
        states: 'disabled' (no client) · 'idle' (connected, stopped) · 'running'."""
        self._run_state = state
        if not getattr(self, "_run_btn", None):
            return
        if state == "disabled":
            self._run_btn.set_look("▶  START", DARK, EDGE_GOLD, FAINT, False)
        elif state == "idle":
            self._run_btn.set_look("▶  START", GOLD, GOLD, DARK, True)
        else:  # running
            self._run_btn.set_look("■  STOP", DARK, GOLD, GOLD, True)

    def _on_run_click(self):
        if self._run_state == "running":
            self._stop()
        elif self._run_state == "idle":
            self._start()

    def _on_connected(self):
        self._lbl_conn.config(text="● Client: connected", fg=GREEN)
        self.log("League client detected — connected automatically.")
        # Auto-start automation so it's already running by the time champ
        # select begins — no need to click Start manually.
        self._start()
        self.refresh_opgg_stats()   # now that a summoner is available

    def _on_disconnected(self):
        self._lbl_conn.config(text="● Client: waiting", fg=MUTED)
        self._set_run_state("disabled")
        self._engine.stop()
        self.log("League client closed. Waiting for it to reopen…")

    def _start(self):
        self._engine.start()
        self._set_run_state("running")
        self.log("Automation started.")

    def _stop(self):
        self._engine.stop()
        self._set_run_state("idle")
        self.log("Automation stopped.")

    # ── Launch at Windows startup (per-user, no admin) ─────────────────────────
    _RUN_KEY  = r"Software\Microsoft\Windows\CurrentVersion\Run"
    _RUN_NAME = "LOL Client Tool"

    def _startup_enabled(self) -> bool:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._RUN_KEY) as k:
                winreg.QueryValueEx(k, self._RUN_NAME)
            return True
        except Exception:
            return False

    def _set_startup(self, enable: bool):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
                if enable:
                    if not getattr(sys, "frozen", False):
                        self.log("Launch at startup only works in the packaged exe.")
                        return
                    # "--startup" makes it start hidden in the tray.
                    cmd = f'"{sys.executable}" --startup'
                    winreg.SetValueEx(k, self._RUN_NAME, 0, winreg.REG_SZ, cmd)
                    self.log("Will launch at Windows startup (minimised to tray).")
                else:
                    try:
                        winreg.DeleteValue(k, self._RUN_NAME)
                    except FileNotFoundError:
                        pass
                    self.log("Removed from Windows startup.")
        except Exception as e:
            self.log(f"Startup setting failed: {e}")

    # ── System tray ────────────────────────────────────────────────────────────
    def _setup_tray(self):
        self._tray = None
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception:
            # No tray support — closing the window just exits (default behaviour).
            return
        img = Image.new("RGBA", (64, 64), (24, 24, 24, 255))
        d = ImageDraw.Draw(img)
        d.ellipse((8, 8, 56, 56), fill=(200, 170, 60, 255))
        d.text((26, 22), "L", fill=(20, 20, 20, 255))
        menu = pystray.Menu(
            pystray.MenuItem("Open", lambda *_: self.after(0, self._show_window),
                             default=True),
            pystray.MenuItem(
                "Gold overlay",
                lambda *_: self.after(0, lambda: self._set_gold_overlay(
                    not self.cfg.get("goldDiffEnabled", True))),
                checked=lambda _item: bool(self.cfg.get("goldDiffEnabled", True))),
            pystray.MenuItem("Quit", lambda *_: self.after(0, self._quit_app)),
        )
        self._tray = pystray.Icon("loltool", img, "LOL Client Tool", menu)
        threading.Thread(target=self._tray.run, daemon=True).start()
        # Closing the window hides to tray instead of quitting (keeps automation
        # running in the background).
        self.protocol("WM_DELETE_WINDOW", self._hide_to_tray)

    def _hide_to_tray(self):
        self.withdraw()

    def _show_window(self):
        self.deiconify()
        self.lift()
        self.focus_force()

    def _quit_app(self):
        try:
            if self._tray:
                self._tray.stop()
        except Exception:
            pass
        self.destroy()
        os._exit(0)

    def _on_phase_change(self, phase):
        """Engine callback: reset ready state on champ select, update overlay.
        Entering champ select opens the Scouting tab (pick suggestions) until
        your pick locks — lock-in then switches to Builds. Only the tab
        changes: the window is never raised or focused."""
        locked = None
        if phase == "ChampSelect" and getattr(self, "_prev_phase", "") != "ChampSelect":
            try:
                locked = self._my_locked_champion()     # engine thread: LCU call here
            except Exception:
                locked = None

        def _do():
            prev = getattr(self, "_prev_phase", "")
            self._prev_phase = phase
            if phase == "ChampSelect":
                self._party_ready = False
                if prev != "ChampSelect" and not locked:
                    try:
                        self._show_page("Scouting")
                    except Exception:
                        pass
            if prev == "ReadyCheck" and phase in ("Lobby", "Matchmaking"):
                self._party_ready = False
            if hasattr(self, "_overlay"):
                self._overlay.set_phase(phase)
            if hasattr(self, "_build_overlay"):
                self._build_overlay.set_phase(phase)
        self.after(0, _do)

    def _on_auto_switch(self, key: str, value: bool):
        """Called when a dashboard ToggleSwitch is clicked."""
        self.cfg[key] = bool(value)
        save_config(self.cfg)
        self._set_timer_enabled(key, bool(value))
        # Keep Settings panel checkbox in sync if it exists.
        if key == "autoAcceptInvites" and hasattr(self, "_invite_var"):
            self._invite_var.set(bool(value))

    def _set_timer_enabled(self, key: str, enabled: bool):
        """Dim/undim a toggle's dashboard timer slider to match its state —
        the slider IS that toggle's setting, so it reads as live only when
        the automation above it is actually on."""
        parts = self._timer_widgets.get(key)
        if not parts:
            return
        slider, icon, val_lbl = parts
        slider.set_enabled(enabled)
        icon.config(fg=MUTED if enabled else FAINT)
        val_lbl.config(fg=TEXT if enabled else FAINT)

    def _toggle_auto(self, key: str):
        """Flip an automation programmatically (external trigger / hotkey)."""
        default = DEFAULT_CONFIG.get(key, True)
        active  = not bool(self.cfg.get(key, default))
        self.cfg[key] = active
        save_config(self.cfg)
        sw = self._auto_switches.get(key)
        if sw:
            sw.set(active)   # reflect on the dashboard toggle (silent)
        self._set_timer_enabled(key, active)
        if key == "autoAcceptInvites" and hasattr(self, "_invite_var"):
            self._invite_var.set(active)

    def _toggle_party_ready(self):
        """Toggle your ready state and broadcast it to the relay so every party
        member's tool can tally it. The leader's tool starts queue once everyone
        is ready."""
        if not self._connected:
            self.log("Ready Up: connect to the League client first.")
            return

        eng  = self._engine
        # Use the engine's state as truth — it may have auto-reset _i_am_ready
        # (e.g. when dropping to solo) without the App's _party_ready following.
        want = not eng._i_am_ready
        # Optimistic update — reflect the new state immediately in the overlay.
        pc  = eng._present_count
        self._party_ready        = want
        eng._i_am_ready          = want
        eng._ready_count         = max(0, min(pc, eng._ready_count + (1 if want else -1)))

        def _do():
            ok = eng.broadcast_party_ready(want, log_all=want)
            if ok:
                self.log(f"You are {'READY' if want else 'not ready'}.")
            else:
                # Server rejected — revert all three optimistic fields.
                self._party_ready = not want
                eng._i_am_ready   = not want
                eng._ready_count  = max(0, min(eng._present_count,
                                               eng._ready_count - (1 if want else -1)))
                self.log("Ready Up: couldn't register — set a Relay URL in Settings "
                         "and make sure you're in a party lobby.")

        threading.Thread(target=_do, daemon=True).start()

    def _reset_overlay_pos(self):
        for k in ("overlayRelX", "overlayRelY", "overlayPosVersion"):
            self.cfg.pop(k, None)
        save_config(self.cfg)
        if self._overlay:
            self._overlay._rel_x = None
            self._overlay._rel_y = None
        self.log("Overlay position reset — it will re-centre next time the client is detected.")

    def _toggle_overlay_enabled(self):
        new_val = not self.cfg.get("overlayEnabled", True)
        self.cfg["overlayEnabled"] = new_val
        save_config(self.cfg)
        if hasattr(self, "_overlay_enabled_var"):
            self._overlay_enabled_var.set(new_val)
        self.log(f"Overlay {'enabled' if new_val else 'disabled'} (hotkey).")

    def _set_spell_key(self, key: str, label: str):
        """Settings: pin a summoner spell to D or F (label 'Any' clears it).
        A spell can only own one key, so picking it for D clears it from F
        and vice versa."""
        sid = next((i for i, n in SPELL_KEY_CHOICES if n == label), 0)
        other = "F" if key == "D" else "D"
        self.cfg[f"spellKey{key}"] = sid
        if sid and int(self.cfg.get(f"spellKey{other}") or 0) == sid:
            self.cfg[f"spellKey{other}"] = 0
            var = getattr(self, "_spell_key_vars", {}).get(other)
            if var is not None:
                var.set("Any")
        save_config(self.cfg)
        d = _spell_name(self.cfg["spellKeyD"]) if self.cfg.get("spellKeyD") else "any"
        f = _spell_name(self.cfg["spellKeyF"]) if self.cfg.get("spellKeyF") else "any"
        self.log(f"Summoner spell keys: D = {d}, F = {f}.")

    def _set_build_overlay_visible(self, on: bool):
        ov = getattr(self, "_build_overlay", None)
        if ov is None:
            return
        if on:
            ov.show()
        else:
            ov.hide()
        if hasattr(self, "_build_overlay_var"):
            self._build_overlay_var.set(bool(on))

    def _toggle_build_overlay(self):
        """Flip the build-path overlay (hotkey / Stream Deck / settings)."""
        ov = getattr(self, "_build_overlay", None)
        if ov is None:
            return
        self._set_build_overlay_visible(not ov.is_visible())
        self.log(f"Build overlay {'shown' if ov.is_visible() else 'hidden'} "
                 f"({_overlay_combo_label(self.cfg.get('buildOverlayKey') or '')}).")

    def _reset_build_overlay_pos(self):
        ov = getattr(self, "_build_overlay", None)
        if ov is not None:
            ov.reset_position()
        self.log("Build overlay position reset.")

    def _watch_overlay_hotkey(self):
        """Background thread: polls GetAsyncKeyState for the global keybinds —
        the ready-up overlay toggle and the build overlay toggle. Each fires
        once per press (edge-triggered), with every modifier of the combo held."""
        binds = {
            "overlayToggleKey": self._toggle_overlay_enabled,
            "buildOverlayKey":  self._toggle_build_overlay,
        }
        was_down = {k: False for k in binds}
        gaks = ctypes.windll.user32.GetAsyncKeyState
        while True:
            for cfg_key, action in binds.items():
                combo = (self.cfg.get(cfg_key) or "").strip()
                mod_vks, key_vk = _overlay_parse_combo(combo) if combo else ([], 0)
                if key_vk:
                    key_down  = bool(gaks(key_vk) & 0x8000)
                    mods_down = all(bool(gaks(m) & 0x8000) for m in mod_vks)
                    is_down   = key_down and mods_down
                    if is_down and not was_down[cfg_key]:
                        self.after(0, action)
                    was_down[cfg_key] = is_down
                else:
                    was_down[cfg_key] = False
            time.sleep(0.05)

    # ── in-game spent-gold overlay ───────────────────────────────────────────
    def _set_gold_overlay(self, on):
        """Turn the in-game gold overlay on or off (Settings checkbox and the
        tray menu share this); the watcher reads the setting every pass."""
        self.cfg["goldDiffEnabled"] = bool(on)
        save_config(self.cfg)
        var = getattr(self, "_gold_diff_var", None)
        if var is not None and var.get() != bool(on):
            var.set(bool(on))
        tray = getattr(self, "_tray", None)
        if tray is not None:
            try:
                tray.update_menu()
            except Exception:
                pass

    @staticmethod
    def _gold_fetch():
        """The live game's allgamedata, or None when no game is running."""
        try:
            r = requests.get("https://127.0.0.1:2999/liveclientdata/allgamedata",
                             timeout=1.0, verify=False)
            if r.status_code == 200:
                d = r.json()
                if isinstance(d, dict) and d.get("allPlayers"):
                    return d
        except Exception:
            pass
        return None

    def _gold_lane_hint(self, p, cache):
        import gold_overlay as go
        champ = str(p.get("championName") or "")
        try:
            cid = int(self.ddragon.find_id_fuzzy(champ) or 0)
        except Exception:
            cid = 0
        name = str(p.get("riotIdGameName") or go.riot_id(p).split("#")[0])
        tag = str(p.get("riotIdTagLine") or "")
        roles, croles = _scout_role_shares(cache.get((name, tag)), cid, champ)
        return {"pos": p.get("position"), "spells": go.spell_ids(p, SPELL_IMG),
                "roles": roles, "champ_roles": croles,
                "classes": self.ddragon.tags(cid) if cid else []}

    def _gold_model(self, data):
        """Plain data for the gold panel from allgamedata, or None when the
        mode has no two sides to compare (Arena)."""
        import gold_overlay as go
        players = [p for p in data.get("allPlayers") or [] if isinstance(p, dict)]
        gd = data.get("gameData") or {}
        try:
            mapn = int(gd.get("mapNumber") or 0)
        except (TypeError, ValueError):
            mapn = 0
        if len(players) < 2 or mapn == 30 or str(gd.get("gameMode")) == "CHERRY":
            return None
        rift = mapn == 11
        key = tuple(sorted((go.riot_id(p), str(p.get("championName")),
                            str(p.get("position"))) for p in players))
        if rift and key != self._gold_lanes_key:
            cache = self._scout_copy_cache()
            lanes = {}
            for team in ("ORDER", "CHAOS"):
                tp = [p for p in players if p.get("team") == team]
                hints = [self._gold_lane_hint(p, cache) for p in tp]
                for p, lane in zip(tp, _scout_assign_lanes(hints)):
                    lanes[go.riot_id(p)] = lane
            self._gold_lanes_key, self._gold_lanes = key, lanes
        ap = data.get("activePlayer") or {}
        me = ap.get("riotId") or ap.get("summonerName") or ""
        return go.build_model(players, me, self.ddragon.item_costs(),
                              self._gold_lanes if rift else {},
                              icon_of=self.ddragon.find_id_fuzzy, pair_by_lane=rift)

    @staticmethod
    def _gold_find_board(rect):
        """(centre x, first-row top, row height) of the open scoreboard in
        screen pixels, found from its centre divider in a grab of a narrow
        band down the middle of the game window; None if not seen. The grab
        leaves out layered windows, so our own badges never get in the way."""
        import gold_overlay as go
        from PIL import ImageGrab
        l, t, r, b = rect
        w, h = r - l, b - t
        cx, half = l + w // 2, max(20, w // 64)
        band = (cx - half, t + int(h * 0.08), cx + half + 1, t + int(h * 0.95))
        try:
            strip = ImageGrab.grab(bbox=band, all_screens=True)
        except Exception as e:
            _dbg(f"[gold] grab: {e}")
            return None
        f = go.find_divider(strip, int(h * 0.2))
        if not f or not (h * 0.15 <= f[2] - f[1] <= h * 0.6):
            return None
        x, top, bottom = f
        return band[0] + x, band[1] + top, (bottom - top) / 5.0

    def _watch_gold_diff(self):
        """Daemon thread: the spent-gold overlay. While a game runs it reads
        the Live Client Data API (every 3 s; twice a second while shown). The
        panel shows only while the scoreboard key is held with the game window
        in front, and it is a click-through window that never takes focus.
        The key is only read (GetAsyncKeyState), never swallowed."""
        import gold_overlay as go
        go.dpi_aware_thread()          # window rectangles in real pixels
        u = ctypes.WinDLL("user32")
        u.GetForegroundWindow.restype = ctypes.c_void_p
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        u.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        exe_of: dict = {}

        def game_window():
            hwnd = u.GetForegroundWindow()
            if not hwnd:
                return None
            pid = ctypes.wintypes.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            name = exe_of.get(pid.value)
            if name is None:
                try:
                    name = psutil.Process(pid.value).name()
                except Exception:
                    name = ""
                exe_of[pid.value] = name
            return hwnd if name.lower() == "league of legends.exe" else None

        overlay = painter = None
        data, fetched, shown_key, img = None, 0.0, None, None
        hold_t0, hold_geo, grabs, last_rel = None, None, 0, None
        while True:
            try:
                cfg = self.cfg
                if not cfg.get("goldDiffEnabled", True):
                    if overlay and overlay.visible:
                        overlay.hide()
                    time.sleep(0.5)
                    continue
                mods, vk = _overlay_parse_combo(str(cfg.get("goldDiffKey") or "Tab"))
                held = bool(vk) and bool(u.GetAsyncKeyState(vk) & 0x8000) and \
                    all(bool(u.GetAsyncKeyState(m) & 0x8000) for m in mods)
                game = game_window() if held else None
                now = time.monotonic()
                if now - fetched >= (0.5 if game else 3.0):
                    fetched = now
                    data = self._gold_fetch()
                    if data and not game:
                        self.ddragon.item_costs()   # prices ready before the first look
                m = self._gold_model(data) if (game and data) else None
                if not game:
                    hold_t0, hold_geo, grabs, last_rel = None, None, 0, None
                show = None
                if m and m["rows"]:
                    r = ctypes.wintypes.RECT()
                    u.GetWindowRect(game, ctypes.byref(r))
                    rect = (r.left, r.top, r.right, r.bottom)
                    wkey = f"{r.right - r.left}x{r.bottom - r.top}"
                    boards = cfg.setdefault("goldDiffBoards", {})
                    saved = boards.get(wkey)      # [x, top, row] inside the window
                    if hold_t0 is None:
                        # the spot is fixed for the whole hold: it never
                        # moves or resizes while the key is down
                        hold_t0, hold_geo, grabs, last_rel = now, saved, 0, None
                    # Two looks a hold, once the key has been down 0.5 s (the
                    # board grows out from its middle as it opens); a reading
                    # counts when both agree. A mis-read divider (half-open
                    # board, or part of the faint line lost against a bright
                    # scene) always comes out SHORTER than the real one, so
                    # the longest stable reading for this window size wins
                    # and a shorter one never replaces it. Settings → "Find
                    # the scoreboard again" forgets it (after a HUD-scale
                    # change). A new spot applies from the next press.
                    limit = 2 if saved else 6
                    if grabs < limit and now - hold_t0 >= 0.5 + 0.15 * grabs:
                        grabs += 1
                        found = self._gold_find_board(rect)
                        rel = ([found[0] - r.left, found[1] - r.top, round(found[2], 1)]
                               if found else None)
                        if rel and last_rel and all(abs(a - b) <= 2
                                                    for a, b in zip(rel, last_rel)):
                            grabs = limit
                            if saved is None or rel[2] * 5 > saved[2] * 5 + 2:
                                boards[wkey] = rel
                                save_config(cfg)
                                _dbg(f"[gold] scoreboard divider at {rel} in a {wkey} window")
                            if hold_geo is None:
                                hold_geo = rel
                        last_rel = rel
                        if grabs >= limit and hold_geo is None and saved is None:
                            _dbg(f"[gold] scoreboard divider not found in {wkey}; "
                                 f"using the default spot")
                    if hold_geo:
                        show = (r.left + hold_geo[0], r.top + hold_geo[1], hold_geo[2])
                    elif grabs >= 6:
                        hold_geo = list(go.board_in(rect))
                        hold_geo = [hold_geo[0] - r.left, hold_geo[1] - r.top, hold_geo[2]]
                        show = (r.left + hold_geo[0], r.top + hold_geo[1], hold_geo[2])
                if show:
                    cx, top, row = show
                    try:
                        size = float(cfg.get("goldDiffSize") or 1.0)
                    except (TypeError, ValueError):
                        size = 1.0
                    if painter is None:
                        painter = go.BoardPainter(None, 1.0)
                    if overlay is None:
                        overlay = go.LayeredOverlay()
                    k = (repr(m), round(row, 1), size)
                    if k != shown_key:
                        img, shown_key = painter.column(m, row, size), k
                    pic, ox, oy = img          # divider x / divider top inside it
                    overlay.show(pic, int(cx - ox), int(top - oy))
                elif overlay and overlay.visible:
                    overlay.hide()
                time.sleep(0.03 if data else 0.25)
            except Exception as e:
                _dbg(f"[gold] {e}")
                time.sleep(1.0)

    def _make_keybind_button(self, parent, cfg_key: str):
        """A 'press a key' capture button bound to cfg[cfg_key] (a combo string
        such as 'Ctrl+Z'). Click it, press the key (hold Ctrl/Alt/Shift for a
        combo); Esc clears; a 5 s timeout keeps the old binding."""
        raw = str(self.cfg.get(cfg_key) or "")
        btn = tk.Button(parent, text=f"  {_overlay_combo_label(raw)}  ",
                        bg=BTN_BG, fg=WHITE, activebackground=BTN_HOV,
                        relief="flat", font=FONT_BTN, padx=8, pady=2,
                        cursor="hand2")

        def _start_capture():
            self.focus_set()   # pull focus away from any text entry
            btn.config(text="  Press a key…  ", fg=MUTED, state="disabled")
            _tid = [None]

            def _commit(combo):
                if _tid[0]:
                    self.after_cancel(_tid[0])
                try:
                    self.unbind("<KeyPress>")
                except Exception:
                    pass
                self.cfg[cfg_key] = combo
                save_config(self.cfg)
                lbl = _overlay_combo_label(combo) if combo else "None"
                btn.config(text=f"  {lbl}  ", fg=WHITE, state="normal")

            def _on_key(ev):
                key = ev.keysym
                if key in _OVERLAY_IGNORE_KEYS:
                    return   # modifier-only press — keep waiting
                # Plain Escape = clear the keybind
                if key == "Escape" and not (ev.state & 0x4) and not (ev.state & 0x1):
                    _commit("")
                    return
                mods = []
                if ev.state & 0x4:      mods.append("Ctrl")
                if ev.state & 0x1:      mods.append("Shift")
                if ev.state & 0x20000:  mods.append("Alt")
                key2 = key.upper() if len(key) == 1 else key
                combo = "+".join(mods + [key2])
                if _overlay_key_vk(key2):          # only keys we can poll
                    _commit(combo)
                else:
                    _commit(self.cfg.get(cfg_key) or "")   # restore

            self.bind("<KeyPress>", _on_key)
            _tid[0] = self.after(5000, lambda: _commit(
                self.cfg.get(cfg_key) or ""))   # 5 s timeout

        btn.config(command=_start_capture)

        # Hover tooltip listing what can be bound.
        _tip = [None]
        def _tip_show(_e):
            x = btn.winfo_rootx()
            y = btn.winfo_rooty() + btn.winfo_height() + 4
            w = tk.Toplevel(btn)
            w.wm_overrideredirect(True)
            w.wm_geometry(f"+{x}+{y}")
            tk.Label(w,
                     text="Click, then press any key:\n"
                          "  A–Z  ·  0–9  ·  F1–F12\n"
                          "  Home  ·  End  ·  Insert  ·  Delete  ·  PgUp  ·  PgDn  ·  Tab\n\n"
                          "Hold Ctrl, Alt, or Shift for combos (e.g. Ctrl+Z)\n"
                          "Press Esc to clear the keybind",
                     bg=TIP_BG, fg=TEXT, font=FONT_SMALL,
                     padx=10, pady=8, justify="left",
                     relief="solid", borderwidth=1).pack()
            _tip[0] = w
        def _tip_hide(_e):
            if _tip[0]:
                _tip[0].destroy()
                _tip[0] = None
        btn.bind("<Enter>", _tip_show)
        btn.bind("<Leave>", _tip_hide)
        return btn

    def _on_ready_up_toggle(self):
        enabled = self._ready_up_var.get()
        self.cfg["readyUpEnabled"] = enabled
        save_config(self.cfg)
        if not enabled:
            def _disconnect():
                try:
                    self._engine.broadcast_party_ready(False)
                except Exception:
                    pass
                self._engine._i_am_ready    = False
                self._engine._ready_count   = 0
                self._engine._present_count = 0
                self._party_ready = False
            threading.Thread(target=_disconnect, daemon=True).start()
        self.log(f"Ready Up {'enabled' if enabled else 'disabled'}.")

    def _save(self):
        if hasattr(self, "_overlay_enabled_var"):
            self.cfg["overlayEnabled"] = self._overlay_enabled_var.get()
        if hasattr(self, "_ready_up_var"):
            self.cfg["readyUpEnabled"] = self._ready_up_var.get()
        if hasattr(self, "_relay_var"):
            self.cfg["relayUrl"] = self._relay_var.get().strip()
        if hasattr(self, "_invite_var"):
            self.cfg["autoAcceptInvites"] = self._invite_var.get()
        if hasattr(self, "_invite_whitelist_var"):
            raw = self._invite_whitelist_var.get()
            self.cfg["inviteWhitelist"] = [n.strip() for n in raw.split(",")
                                           if n.strip()]
        if hasattr(self, "_neeko_sound_var"):
            self.cfg["neekoSoundEnabled"] = self._neeko_sound_var.get()
        if hasattr(self, "_neeko_vol_var"):
            self.cfg["neekoSoundVolume"] = self._neeko_vol_var.get()
        if hasattr(self, "_ban_scouting_var"):
            self.cfg["autoBanScouting"] = self._ban_scouting_var.get()
        save_config(self.cfg)
        self.log("Config saved.")

    def _manual_update_check(self):
        """Settings button: check GitHub for a newer release and, if found,
        offer to download + install it. Reports the result either way."""
        import tkinter.messagebox as _mb
        self.log("Checking for updates…")

        def _do():
            try:
                status, tag, dl_url, notes, link = _fetch_update()
                if status != 200:
                    self.log(f"Update check failed: HTTP {status}")
                    self.after(0, lambda: _mb.showwarning(
                        "Update check failed",
                        f"Could not reach GitHub (HTTP {status}).",
                        parent=self))
                    return
                if not tag:
                    self.log(f"You're on the latest version (v{APP_VERSION}).")
                    self.after(0, lambda: _mb.showinfo(
                        "Up to date",
                        f"You're running the latest version (v{APP_VERSION}).",
                        parent=self))
                    return
                if not dl_url:
                    self.log("A newer release exists but has no .exe asset.")
                    return
                self.after(0, lambda: _update_prompt(self, tag, dl_url, self.log,
                                                     notes, link))
            except Exception as e:
                self.log(f"Update check error: {e}")
                self.after(0, lambda e=e: _mb.showwarning(
                    "Update check failed", str(e), parent=self))

        threading.Thread(target=_do, daemon=True).start()

    # ── List management (called by RolePanel) ─────────────────────────────────
    def refresh_list(self, role: str, key: str):
        panel = self._role_panels.get(role)
        if panel is None:
            return
        champ_list = panel.get_champ_list(key)
        items = [(int(cid), self.ddragon.name(int(cid)))
                 for cid in self.cfg["roleChampions"][role][key]]
        champ_list.set_items(items)

    def _refresh_all(self):
        for role in ROLES:
            for k in ("picks", "bans"):
                    self.refresh_list(role, k)
        self.refresh_list(ARAM_ROLE, "picks")
        self._refresh_permabans()

    # ── Permaban (global, always banned first) ─────────────────────────────────
    def _refresh_permabans(self):
        if not hasattr(self, "_perma_list"):
            return
        items = [(int(cid), self.ddragon.name(int(cid)))
                 for cid in self.cfg.get("permaBans", [])]
        self._perma_list.set_items(items)

    def _perma_ac_update(self, *_):
        if not hasattr(self, "_perma_ac"):
            return
        q = self._perma_var.get().lower().strip()
        self._perma_ac.delete(0, "end")
        if not q:
            self._perma_ac.grid_remove()
            return
        hits = [n for n in self.ddragon.all_display_names() if q in n.lower()][:6]
        if not hits:
            self._perma_ac.grid_remove()
            return
        for h in hits:
            self._perma_ac.insert("end", "  " + h)
        self._perma_ac.grid(row=1, column=1, sticky="we", padx=8, pady=(4, 0))

    def _perma_ac_select(self, _evt):
        sel = self._perma_ac.curselection()
        if sel:
            self._add_permaban(self._perma_ac.get(sel[0]).strip())

    def _perma_enter(self):
        # Enter adds the top dropdown match; falls back to the typed text.
        if hasattr(self, "_perma_ac") and self._perma_ac.size() > 0:
            self._add_permaban(self._perma_ac.get(0).strip())
        else:
            self._add_permaban()

    def _add_permaban(self, name: str = ""):
        name = (name or self._perma_var.get()).strip()
        if not name:
            return
        cid = self.ddragon.find_id(name)
        if cid is None:
            self.log(f"Unknown champion: {name!r}")
            return
        lst = self.cfg.setdefault("permaBans", [])
        if cid not in lst:
            lst.append(cid)
            save_config(self.cfg)
            self._refresh_permabans()
            self.request_icon_prefetch()      # load the new chip's portrait
            self.log(f"Permaban added: {self.ddragon.name(cid)}")
        self._perma_var.set("")
        if hasattr(self, "_perma_ac"):
            self._perma_ac.grid_remove()

    def _remove_permaban(self, cid):
        """Called by a permaban chip's × remove hotspot."""
        cid = int(cid)
        lst = self.cfg.get("permaBans", [])
        if cid in lst:
            removed = self.ddragon.name(cid)
            lst.remove(cid)
            save_config(self.cfg)
            self._refresh_permabans()
            self.log(f"Permaban removed: {removed}")

    def _reorder_permabans(self, order):
        """Called when permaban chips are drag-reordered."""
        self.cfg["permaBans"] = [int(c) for c in order]
        save_config(self.cfg)
        self.log("Reordered permaban priority.")

    def reorder_items(self, role: str, key: str, new_order: list):
        """Called by ChampionList once a drag-and-drop reorder is dropped."""
        self.cfg["roleChampions"][role][key] = [int(cid) for cid in new_order]
        save_config(self.cfg)              # persist the new order immediately
        self.log(f"Reordered {ROLE_LABEL[role]} {key[:-1]} priority.")

    def remove_item(self, role: str, key: str, cid: int):
        lst = self.cfg["roleChampions"][role][key]
        if cid in lst:
            name = self.ddragon.name(cid)
            lst.remove(cid)
            save_config(self.cfg)          # persist the removal immediately
            self.refresh_list(role, key)
            self.log(f"Removed {name} from {ROLE_LABEL[role]} {key[:-1]} list")

    def move_between_lists(self, role: str, from_key: str, to_key: str,
                           cid: int, insert_index: int):
        """Called by RolePanel when a chip is dragged from one priority list
        (picks/bans) to the other within the same role. Caps the destination
        at MAX_PRIORITY_ITEMS — if the drop pushes it past that, the 6th
        champion (whoever now sits at that position) is bumped off."""
        cid = int(cid)
        src = self.cfg["roleChampions"][role][from_key]
        dst = self.cfg["roleChampions"][role][to_key]
        if cid in src:
            src.remove(cid)
        if cid in dst:
            dst.remove(cid)   # shouldn't happen, but avoid a duplicate
        dst.insert(max(0, min(insert_index, len(dst))), cid)
        bumped = None
        if len(dst) > MAX_PRIORITY_ITEMS:
            bumped = dst.pop(MAX_PRIORITY_ITEMS)
        save_config(self.cfg)
        self.refresh_list(role, from_key)
        self.refresh_list(role, to_key)
        self.log(f"Moved {self.ddragon.name(cid)} from {ROLE_LABEL[role]} "
                 f"{from_key[:-1]} to {to_key[:-1]} list")
        if bumped is not None:
            self.log(f"{ROLE_LABEL[role]} {to_key[:-1]} list capped at "
                     f"{MAX_PRIORITY_ITEMS} — removed {self.ddragon.name(bumped)}.")

    # ── op.gg Auto-fill ───────────────────────────────────────────────────────
    def _open_opgg_dialog(self):
        if not self.ddragon.all_display_names():
            self.log("Champion data not loaded yet — please wait a moment.")
            return
        OpGGDialog(self)

    def _opgg_fetch(self, game_name: str, tag_line: str, region: str,
                    status_fn) -> list | None:
        """Fetch op.gg season champion stats via MCP API. Returns [(role, name, games, wins), ...]."""
        status_fn(f"Fetching {game_name}#{tag_line} season stats…")

        def _post(body):
            """Reply text of one request (retried once after 15 s on failure)."""
            def _note(exc):
                status_fn(f"op.gg lookup failed — retrying in {OPGG_RETRY_DELAY} s…", RED)
            return _opgg_post(body, 15, on_retry=_note)

        # ── Request 1: season champion stats ─────────────────────────────────
        profile_body = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {
                "name": "lol_get_summoner_profile",
                "arguments": {
                    "game_name": game_name, "tag_line": tag_line,
                    "region": region.upper(),
                    "desired_output_fields": ["data.summoner.most_champions"],
                },
            },
        }
        # ── Request 2: meta champion→primary-role map ─────────────────────────
        meta_body = {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {
                "name": "lol_list_lane_meta_champions",
                "arguments": {
                    "region": region.upper(),
                    "desired_output_fields": [
                        "data.positions.top[].champion",    "data.positions.top[].role_rate",
                        "data.positions.mid[].champion",    "data.positions.mid[].role_rate",
                        "data.positions.jungle[].champion", "data.positions.jungle[].role_rate",
                        "data.positions.adc[].champion",    "data.positions.adc[].role_rate",
                        "data.positions.support[].champion","data.positions.support[].role_rate",
                    ],
                },
            },
        }
        try:
            profile_text = _post(profile_body)
            meta_text    = _post(meta_body)
        except Exception as e:
            status_fn(f"Network error: {e}", RED)
            return None

        if not profile_text or not meta_text:
            status_fn("No data returned from op.gg.", RED)
            return None

        status_fn("Parsing season stats…")

        # ── Parse season champion stats ───────────────────────────────────────
        # Format: ChampionStat(id, play, win, lose, ...numbers/nulls..., "champion_name")
        champ_stats: dict = {}
        for mo in _re.finditer(
            r'ChampionStat\(\d+,(\d+),(\d+),[^"]*"([^"]+)"\)', profile_text
        ):
            games, wins, name = int(mo.group(1)), int(mo.group(2)), mo.group(3)
            if games > 0:
                champ_stats[name] = (games, wins)

        # No ranked games this season is fine: champion mastery fills the
        # roles instead (see _autofill_role_picks).

        # ── Parse meta champion→role map (role_rate = fraction of games in that lane) ──
        # Response: Positions([...top...],[...mid...],[...jungle...],[...adc...],[...support...]))
        pos_m = _re.search(r'Positions\(\[(.*)\]\)\)', meta_text, _re.DOTALL)
        if not pos_m:
            status_fn("Could not parse meta champion roles.", RED)
            return None

        role_order = ["top", "middle", "jungle", "bottom", "utility"]
        champ_role: dict = {}  # name -> {role: rate}, every lane it's played in
        for role, segment in zip(role_order, pos_m.group(1).split("],[")):
            for mo in _re.finditer(r'Top\("([^"]+)",([\d.]+)\)', segment):
                name, rate = mo.group(1), float(mo.group(2))
                champ_role.setdefault(name, {})[role] = max(
                    rate, champ_role.get(name, {}).get(role, 0.0))

        # ── Fetch recent match history for exact role overrides ───────────────
        status_fn("Cross-referencing recent games for role accuracy…")
        hist_body = {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {
                "name": "lol_list_summoner_matches",
                "arguments": {
                    "game_name": game_name, "tag_line": tag_line,
                    "region": region.upper(), "limit": 20,
                    "desired_output_fields": [
                        "data.game_history[].participants[].champion_name",
                        "data.game_history[].participants[].position",
                        "data.game_history[].participants[].stats.result",
                    ],
                },
            },
        }
        try:
            hist_text = _post(hist_body)
        except Exception:
            hist_text = ""

        # Build champion→role and recent win/loss from match history
        # Recent games are double-counted in the final stats so recently-active
        # champions score higher through the sqrt(games) term in Bayesian scoring.
        hist_role:  dict = {}  # champ -> role (exact, overrides meta)
        hist_extra: dict = defaultdict(lambda: [0, 0])  # champ -> [extra_games, extra_wins]
        if hist_text:
            hist_pat = _re.compile(
                r'Participant\("([^"]+)",(null|"([^"]+)"),Stats\("([^"]+)"\)\)'
            )
            for mo in hist_pat.finditer(hist_text):
                champ  = mo.group(1)
                pos    = mo.group(3)
                result = mo.group(4)
                if pos:
                    hist_role.setdefault(champ, self._opgg_role(pos))
                    hist_extra[champ][0] += 1
                    if result == "WIN":
                        hist_extra[champ][1] += 1

        # ── Combine ───────────────────────────────────────────────────────────
        def _main_role(name):
            rates = champ_role.get(name)
            return max(rates, key=rates.get) if rates else None

        rows = []
        for name, (season_g, season_w) in champ_stats.items():
            role = hist_role.get(name) or _main_role(name)
            if not role:
                continue
            extra_g, extra_w = hist_extra.get(name, [0, 0])
            rows.append((role, name, season_g + extra_g, season_w + extra_w))
        # A role you played a champion in recently fits it, whatever the meta says.
        for name, role in hist_role.items():
            if role:
                champ_role.setdefault(name, {})[role] = 1.0

        # Champion mastery (every champion, any level) fills roles that ranked
        # data leaves short of AUTOFILL_WANT picks.
        mastery_by_id: dict = {}   # champ_id -> champion_points
        try:
            mr = self._lcu.get(
                "/lol-champion-mastery/v1/local-player/champion-mastery"
            )
            if mr.status_code == 200:
                for m in mr.json():
                    pts = int(m.get("championPoints", 0) or 0)
                    if pts > 0:
                        mastery_by_id[int(m["championId"])] = pts
        except Exception:
            pass

        if not rows and not mastery_by_id:
            status_fn("No ranked games this season and no champion mastery to fill from.", RED)
            return None
        total = sum(g for _, _, g, _ in rows)
        if rows:
            status_fn(f"Found {len(rows)} champions from {total} season games (recent games "
                      f"weighted 2×); champion mastery fills roles with fewer than {AUTOFILL_WANT}.")
        else:
            status_fn("No ranked games this season — filling picks from champion mastery.")
        return rows, champ_role, mastery_by_id

    @staticmethod
    def _opgg_role(pos: str) -> str:
        p = pos.lower().strip()
        if p in ("top", "toplane"):                            return "top"
        if p in ("jungle", "jng", "jung", "jungler"):         return "jungle"
        if p in ("mid", "middle", "midlane"):                  return "middle"
        if p in ("bot", "bottom", "adc", "carry", "botlane"): return "bottom"
        if p in ("sup", "supp", "support", "utility"):        return "utility"
        return ""

    def _opgg_apply(self, rows: list, champ_role: dict, mastery_by_id: dict,
                    do_picks: bool, do_bans: bool, dialog: "OpGGDialog"):
        by_role: dict = defaultdict(list)
        for role, name, games, wins in rows:
            bwr   = (wins + 1) / (games + 2)
            score = bwr * _math.sqrt(games)
            by_role[role].append((score, name))
        for role in by_role:
            by_role[role].sort(reverse=True)

        # champ_id → {role: share of its games there}, to decide which roles a
        # mastery champion fits.
        rates_by_id: dict = {}
        for opgg_name, rates in champ_role.items():
            cid = self.ddragon.find_id(opgg_name)
            if cid is not None:
                rates_by_id[cid] = dict(rates)
        ranked_ids: dict = {}
        for role, scored in by_role.items():
            ranked_ids[role] = [c for c in (self.ddragon.find_id(n) for _, n in scored)
                                if c is not None]
        plan = _autofill_role_picks(ranked_ids, rates_by_id, mastery_by_id)

        changed: list = []
        for role in ROLES:
            rc = self.cfg["roleChampions"].setdefault(
                role, {"picks": [], "bans": []}
            )
            if do_picks:
                ids, added = plan[role]
                if added:
                    self.log(
                        f"op.gg auto-fill: not enough ranked games for "
                        f"{ROLE_LABEL[role]} — added by champion mastery: "
                        f"{', '.join(self.ddragon.name(c) or str(c) for c in added)}."
                    )

                if ids:
                    rc["picks"] = ids
                    changed.append(role)
            if do_bans:
                ban_ids = []
                for name in META_BANS.get(role, []):
                    cid = self.ddragon.find_id(name)
                    if cid is not None:
                        ban_ids.append(cid)
                if ban_ids:
                    rc["bans"] = ban_ids

        self._refresh_all()
        save_config(self.cfg)
        self.request_icon_prefetch()
        roles_str = ", ".join(ROLE_LABEL[r] for r in changed) or "none"
        self.log(f"op.gg auto-fill complete. Picks updated: {roles_str}.")
        if do_bans:
            self.log("Ban lists filled with meta suggestions.")
        dialog.destroy()

    # ── Log ───────────────────────────────────────────────────────────────────
    # Messages whose prefix marks them as diagnostics are written to the log file
    # only — they never reach the on-screen log box, keeping the UI clean.
    _DEBUG_PREFIXES = ("[tick]", "[debug]", "[trace]", "[ban]", "[pick]")

    def log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}]  {msg}\n"
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass
        if msg.startswith(self._DEBUG_PREFIXES):
            return   # diagnostic — file only, not shown to the end user
        def _do():
            self._log_box.config(state="normal")
            self._log_box.insert("end", line)
            self._log_box.see("end")
            if int(self._log_box.index("end-1c").split(".")[0]) > 500:
                self._log_box.delete("1.0", "2.0")
            self._log_box.config(state="disabled")
        self.after(0, _do)


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    # Never two copies (any version): see _claim_single_instance.
    _mutex = _claim_single_instance()
    if not _mutex:
        if "--startup" in sys.argv or _signal_running_copy():
            sys.exit(0)            # at login: silent; double-click: window shown
        # The running copy is an older version (no show signal) or runs as
        # administrator: say so.
        _r = tk.Tk(); _r.withdraw()
        tk.messagebox.showinfo(
            "Already Running",
            "LOL Client Tool is already running — open it from the tray icon.",
            parent=_r,
        )
        _r.destroy()
        sys.exit(0)

    if getattr(sys, "frozen", False):
        _exe = Path(sys.executable)
        for _f in (
            _exe.with_name("LOL_Client_Tool_update.exe"),   # pre-1.34.3 updater
            _exe.with_name("lol_update.bat"),
            _exe.with_name(_exe.name + ".bak"),
            _update_paths(_exe)["new"],
        ):
            try: _f.unlink()
            except Exception: pass
        # A failure note older than this exe is stale (installed since).
        try:
            _fail = _update_paths(_exe)["fail"]
            if _fail.exists() and _exe.stat().st_mtime > _fail.stat().st_mtime:
                _fail.unlink()
        except Exception:
            pass

    app = App()
    app.mainloop()