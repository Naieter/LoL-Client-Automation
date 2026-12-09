"""In-game spent-gold overlay.

While the scoreboard key is held in a game, a small arrow sits on the
scoreboard's centre divider in every lane row, pointing at whichever of the
two lane opponents has spent more gold on items, with the gap written in it
and coloured from red (bad for us) through grey to green (good for us). A
team arrow sits under the board. Everything comes from the game's own Live
Client Data API (https://127.0.0.1:2999), which lists every player's items
just as the scoreboard does; items are priced at their full DDragon cost.

The arrows are drawn into a per-pixel-alpha layered window owned by its own
thread: click-through, topmost, never activated, so it cannot take focus
from the game. It is shown with SW_SHOWNOACTIVATE and hidden with SW_HIDE —
Tk is not involved at all.
"""
import ctypes
import ctypes.wintypes as wt
import queue
import re
import threading

from PIL import Image, ImageDraw

from scout_paint import ScoutPainter

LANES = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")


# ── the numbers ───────────────────────────────────────────────────────────────
def item_gold(player, costs):
    """Gold a player has spent on the items they hold: each item at its full
    cost (components included), times its stack count. Consumables (potions,
    control wards, elixirs) don't count. An item the cost table doesn't know
    falls back to the price the game reports."""
    total = 0
    for it in (player or {}).get("items") or []:
        if it.get("consumable"):
            continue
        try:
            iid = int(it.get("itemID") or 0)
            n = max(1, int(it.get("count") or 1))
        except (TypeError, ValueError):
            continue
        c = costs.get(iid) if costs else None
        if c is None:
            try:
                c = int(it.get("price") or 0)
            except (TypeError, ValueError):
                c = 0
        total += int(c) * n
    return total


def riot_id(p):
    """'Name#TAG' for a live player entry (older games only had a name)."""
    rid = str(p.get("riotId") or "")
    if rid:
        return rid
    name, tag = p.get("riotIdGameName"), p.get("riotIdTagLine")
    if name:
        return f"{name}#{tag}" if tag else str(name)
    return str(p.get("summonerName") or "")


def my_team(players, me):
    """'ORDER' or 'CHAOS': the active player's side (ORDER if unknown,
    e.g. spectating)."""
    me = str(me or "").lower()
    me_name = me.split("#")[0]
    for p in players:
        rid = riot_id(p).lower()
        if me and (rid == me or rid.split("#")[0] == me_name):
            return p.get("team") or "ORDER"
    return "ORDER"


def fmt_gold(v, sign=False):
    """12345 → '12.3k', 850 → '850'; sign=True adds '+' to gains."""
    s = "+" if sign and v > 0 else ("-" if v < 0 else "")
    v = abs(int(v))
    body = f"{v / 1000:.1f}k" if v >= 1000 else str(v)
    return s + body


def build_model(players, me, costs, lanes, icon_of=None, pair_by_lane=True):
    """Plain data for the panel.

    players  — the Live Client Data allPlayers list
    me       — the active player's riot id
    lanes    — {riot id: lane} for every player (positions already resolved)
    icon_of  — champion name → champion id, for the portrait (optional)
    pair_by_lane=False (no lanes on this map) pairs players by gold rank.
    """
    side = my_team(players, me)
    me_l = str(me or "").lower()

    def entry(p):
        champ = str(p.get("championName") or "")
        rid = riot_id(p)
        return {"name": rid.split("#")[0], "champ": champ,
                "cid": int(icon_of(champ) or 0) if icon_of else 0,
                "gold": item_gold(p, costs), "level": int(p.get("level") or 0),
                "me": bool(me_l) and rid.lower() == me_l,
                "lane": lanes.get(rid)}

    allies = [entry(p) for p in players if (p.get("team") or "ORDER") == side]
    enemies = [entry(p) for p in players if (p.get("team") or "ORDER") != side]
    rows = []
    if pair_by_lane and all(e["lane"] for e in allies + enemies):
        by = lambda team, lane: next((e for e in team if e["lane"] == lane), None)
        for lane in LANES:
            a, e = by(allies, lane), by(enemies, lane)
            if a or e:
                rows.append({"lane": lane, "ally": a, "enemy": e})
    else:
        allies.sort(key=lambda e: -e["gold"])
        enemies.sort(key=lambda e: -e["gold"])
        for i in range(max(len(allies), len(enemies))):
            rows.append({"lane": None,
                         "ally": allies[i] if i < len(allies) else None,
                         "enemy": enemies[i] if i < len(enemies) else None})
    for r in rows:
        r["diff"] = ((r["ally"] or {}).get("gold", 0)
                     - (r["enemy"] or {}).get("gold", 0))
    at = sum(e["gold"] for e in allies)
    et = sum(e["gold"] for e in enemies)
    return {"rows": rows, "ally_total": at, "enemy_total": et, "diff": at - et,
            "side": side}


# ── where the scoreboard is ───────────────────────────────────────────────────
# The scoreboard's two teams sit either side of a thin bright divider that runs
# from just under the team-kills header to the bottom of the board — exactly
# the five lane rows. Its size changes with the HUD scale and between patches,
# so it is found on screen; this is the fallback (fractions of the game
# window: centre x of the width; first-row top and row height of the height),
# measured from a 1080p screenshot.
DEFAULT_BOARD = (0.5, 347 / 1080, 113 / 1080)


def find_divider(strip, min_len):
    """(x, top, bottom) of the scoreboard's centre divider inside `strip`, a
    picture of a narrow band around the middle of the game window, or None.
    The divider is the longest vertical run (gaps of a few pixels allowed,
    where row lines cross it) of pixels brighter than the pixels 4 px to
    either side; it must be at least `min_len` long."""
    g = strip.convert("L")
    W, H = g.size
    px = g.load()
    best = None
    for x in range(4, W - 4):
        start = last = -1
        gap = 0
        run = (0, 0, 0)
        for y in range(H):
            if px[x, y] - max(px[x - 4, y], px[x + 4, y]) > 6:
                if start < 0:
                    start = y
                last, gap = y, 0
                if last - start > run[0]:
                    run = (last - start, start, last)
            elif start >= 0:
                gap += 1
                if gap > 8:
                    start, gap = -1, 0
        if run[0] and (best is None or run[0] > best[0]):
            best = (run[0], x, run[1], run[2])
    if best is None or best[0] < min_len:
        return None
    return best[1], best[2], best[3]


def board_in(rect, found=None):
    """(centre x, first-row top, row height) in screen pixels for the game
    window `rect` (left, top, right, bottom): from a found divider (x, top,
    bottom in screen pixels) or the fallback fractions."""
    l, t, r, b = rect
    if found:
        x, top, bottom = found
        return x, top, (bottom - top) / 5.0
    fx, ft, fr = DEFAULT_BOARD
    h = b - t
    return l + int((r - l) * fx), t + int(h * ft), h * fr


# ── the picture ───────────────────────────────────────────────────────────────
# bad for us … even … good for us
_TONES = ((-1.0, (232, 64, 87)), (-0.45, (214, 122, 84)), (0.0, (160, 155, 140)),
          (0.45, (78, 196, 160)), (1.0, (10, 200, 185)))
FULL_SWING = 2500          # a lane gap this big (gold) gets the strongest colour


def tone(diff_us, full=FULL_SWING):
    """Colour for a gold gap from our team's point of view: red when they
    out-spend us, grey when even, green when we do; deeper the bigger it is."""
    t = max(-1.0, min(1.0, diff_us / float(full or 1)))
    for (t0, c0), (t1, c1) in zip(_TONES, _TONES[1:]):
        if t0 <= t <= t1:
            f = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
            return tuple(int(round(a + (b - a) * f)) for a, b in zip(c0, c1))
    return _TONES[-1][1]


def points_left(diff_us, my_side):
    """Does the arrow point at the left team? The scoreboard puts blue side
    (ORDER) on the left and red side (CHAOS) on the right, whichever you are."""
    ally_ahead = diff_us > 0
    return ally_ahead == (my_side == "ORDER")


EVEN = 100                 # gaps under this many gold show as 'even'
BAND = 0.18                # badge centre: this far down its row (the empty top band)
TEAM_UP = 0.17             # team badge centre: this far above the divider's top,
                           # between the kill counter and the board


class BoardPainter(ScoutPainter):
    """Paints the badges that sit on the scoreboard's centre divider: one
    arrow per lane row pointing at the bigger spender, coloured by how good
    that is for us, and a team badge under the board."""

    def sizes(self, row_h, size=1.0):
        """(box width, height) of a badge: it sits in the empty band along
        the top of a row, above the icons (the trinket), its box centred on
        the divider and the tip pointing out of it."""
        bh = max(12, int(round(row_h * 0.25 * size)))
        return int(round(bh * 2.5)), bh

    @staticmethod
    def tip(bh):
        return int(bh * 0.45)

    def badge(self, diff_us, left, body, bh, team=False):
        """One badge (RGBA) in League's own look: a dark navy plate with a
        thin light-to-dark gold frame, square at the back and pointed on the
        bigger spender's side. The tone (red … grey … teal, how good it is for us)
        glows in from the point and colours the amount. 'Even' has no point."""
        from PIL import ImageChops, ImageFilter
        even = abs(diff_us) < EVEN
        tip = 0 if even else self.tip(bh)
        bw = body + tip
        col = tone(0 if even else diff_us, FULL_SWING * (3 if team else 1))
        ss = 4
        W, H = bw * ss, bh * ss
        t = tip * ss
        # square at the back: only the point is angled, so nothing on the
        # lower spender's side reads as a second arrow
        if even:
            pts = [(0, 0), (W, 0), (W, H), (0, H)]
        elif left:
            pts = [(0, H / 2), (t, 0), (W, 0), (W, H), (t, H)]
        else:
            pts = [(W, H / 2), (W - t, H), (0, H), (0, 0), (W - t, 0)]
        k = max(1, int(round(bh / 18))) * ss         # frame thickness
        pad = k + 1                                  # so the frame thins at the edges too
        big = Image.new("L", (W + 2 * pad, H + 2 * pad), 0)
        ImageDraw.Draw(big).polygon([(x + pad, y + pad) for x, y in pts], fill=255)
        inner_big = big.filter(ImageFilter.MinFilter(2 * k + 1))
        box = (pad, pad, pad + W, pad + H)
        big, inner_big = big.crop(box), inner_big.crop(box)
        shape = big.resize((bw, bh), Image.LANCZOS)
        inner = inner_big.resize((bw, bh), Image.LANCZOS)
        ring = ImageChops.subtract(shape, inner)

        img = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        # plate: deep navy, a touch lighter at the top
        plate = Image.new("RGBA", (bw, bh), (1, 10, 19, 255))
        top = Image.new("RGBA", (bw, bh), (12, 30, 44, 255))
        plate = Image.composite(plate, top, Image.linear_gradient("L").resize((bw, bh)))
        plate.putalpha(inner.point(lambda v: v * 232 // 255))
        img.alpha_composite(plate)
        # the tone glows in from the point (from both ends when even)
        ramp = Image.linear_gradient("L").rotate(90, expand=True).resize((bw, bh))  # 0 left → 255 right
        if even:
            glow = ImageChops.lighter(ramp, ramp.transpose(Image.FLIP_LEFT_RIGHT)).point(
                lambda v: max(0, v - 150) * 2)
        else:
            glow = (ramp if not left else ramp.transpose(Image.FLIP_LEFT_RIGHT)).point(
                lambda v: max(0, v - 70) * 255 // 185)
        strength = 0.35 if even else 0.42 + 0.4 * min(1.0, abs(diff_us) / FULL_SWING)
        glow = ImageChops.multiply(glow, inner).point(lambda v: int(v * strength))
        tint = Image.new("RGBA", (bw, bh), col + (0,))
        tint.putalpha(glow)
        img.alpha_composite(tint)
        # the gold frame: light at the top, dark at the bottom
        gold = Image.composite(Image.new("RGBA", (bw, bh), (120, 90, 40, 255)),
                               Image.new("RGBA", (bw, bh), (200, 170, 110, 255)),
                               Image.linear_gradient("L").resize((bw, bh)))
        gold.putalpha(ring.point(lambda v: min(255, v * (300 if team else 255) // 255)))
        img.alpha_composite(gold)
        # the amount, in the box, tinted by the tone
        label = "EVEN" if even else fmt_gold(abs(diff_us))
        f = self.font("s" if not team else "b", max(7, bh * 0.62 / self.s))
        cx = bw / 2 + (0 if even else (tip / 2 if left else -tip / 2))
        cy = bh / 2
        txt = tuple(int(a + (b - a) * 0.45) for a, b in zip(col, (240, 230, 210)))
        self.text(img, (cx, cy + 1), label, f, (0, 0, 0), "mm")
        self.text(img, (cx, cy), label, f, txt, "mm")
        return img

    def column(self, m, row_h, size=1.0):
        """The whole overlay in one picture: a badge in the band along the
        top of each lane row, and the team badge just under the kill counter
        (above the divider). Returns (picture, x of the divider in it, y of
        the divider's top in it)."""
        body, bh = self.sizes(row_h, size)
        tip = self.tip(bh)
        W = body + 2 * tip + 4
        cx = W // 2
        y0 = int(row_h * TEAM_UP) + bh // 2 + 2       # room for the team badge
        H = y0 + int(row_h * 5) + 2
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        side = m.get("side", "ORDER")

        def put(diff, cy, team=False):
            lft = points_left(diff, side)
            b = self.badge(diff, lft, body, bh, team)
            x = cx - body // 2 - (b.width - body if lft else 0)   # box centred
            img.alpha_composite(b, (x, int(cy) - bh // 2))

        for i, r in enumerate(m["rows"][:5]):
            if not (r.get("ally") and r.get("enemy")):
                continue
            idx = LANES.index(r["lane"]) if r.get("lane") in LANES else i
            put(r["diff"], y0 + row_h * (idx + BAND))
        put(m["diff"], y0 - row_h * TEAM_UP, team=True)
        return img, cx, y0


# ── the window ────────────────────────────────────────────────────────────────
_user32 = ctypes.WinDLL("user32", use_last_error=True) if hasattr(ctypes, "WinDLL") else None
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True) if hasattr(ctypes, "WinDLL") else None
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if hasattr(ctypes, "WinDLL") else None

LRESULT = ctypes.c_ssize_t
WNDPROC = (ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
           if hasattr(ctypes, "WINFUNCTYPE") else None)


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", ctypes.c_void_p),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", ctypes.c_void_p),
                ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


def _setup_api():
    u, g, k = _user32, _gdi32, _kernel32
    u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    u.DefWindowProcW.restype = LRESULT
    u.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    u.RegisterClassExW.restype = wt.ATOM
    u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                  wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
    u.CreateWindowExW.restype = wt.HWND
    u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    u.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, wt.UINT]
    u.UpdateLayeredWindow.argtypes = [wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT),
                                      ctypes.POINTER(wt.SIZE), wt.HDC,
                                      ctypes.POINTER(wt.POINT), wt.COLORREF,
                                      ctypes.POINTER(_BLENDFUNCTION), wt.DWORD]
    u.GetDC.argtypes = [wt.HWND]
    u.GetDC.restype = wt.HDC
    u.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    u.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
    u.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    u.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    u.DestroyWindow.argtypes = [wt.HWND]
    u.IsWindowVisible.argtypes = [wt.HWND]
    g.CreateCompatibleDC.argtypes = [wt.HDC]
    g.CreateCompatibleDC.restype = wt.HDC
    g.CreateDIBSection.argtypes = [wt.HDC, ctypes.POINTER(_BITMAPINFOHEADER), wt.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
    g.CreateDIBSection.restype = wt.HBITMAP
    g.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    g.SelectObject.restype = wt.HGDIOBJ
    g.DeleteObject.argtypes = [wt.HGDIOBJ]
    g.DeleteDC.argtypes = [wt.HDC]
    k.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    k.GetModuleHandleW.restype = wt.HMODULE


def dpi_aware_thread():
    """Make the calling thread per-monitor DPI aware, so window rectangles
    and the overlay's own coordinates are real screen pixels."""
    try:
        f = _user32.SetThreadDpiAwarenessContext
        f.argtypes = [ctypes.c_void_p]
        f.restype = ctypes.c_void_p
        if not f(ctypes.c_void_p(-4)):           # PER_MONITOR_AWARE_V2
            f(ctypes.c_void_p(-3))               # PER_MONITOR_AWARE
    except Exception:
        pass


def _bgra_premultiplied(img):
    r, g, b, a = img.convert("RGBa").split()      # 'RGBa' = premultiplied alpha
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


class LayeredOverlay:
    """A click-through, never-activated, topmost window showing one RGBA
    picture. show()/hide() are safe from any thread; the window lives on its
    own thread with its own message pump."""

    WS_POPUP = 0x80000000
    EX = (0x00080000 | 0x00000020 | 0x00000008 | 0x00000080 | 0x08000000)
    #     LAYERED    | TRANSPARENT | TOPMOST    | TOOLWINDOW | NOACTIVATE

    def __init__(self, name="LoLToolGoldDiff"):
        self._name = name
        self._q = queue.Queue()
        self._ready = threading.Event()
        self.hwnd = None
        self.visible = False
        self._shown = None            # (id of the picture, x, y) on screen
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(5)

    def show(self, img, x, y):
        self._q.put(("show", img, int(x), int(y)))

    def hide(self):
        self._q.put(("hide",))

    def close(self):
        self._q.put(("close",))

    # ── window thread ──
    def _run(self):
        try:
            _setup_api()
            dpi_aware_thread()
            hinst = _kernel32.GetModuleHandleW(None)
            self._proc = WNDPROC(lambda h, m, w, l: _user32.DefWindowProcW(h, m, w, l))
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = ctypes.cast(self._proc, ctypes.c_void_p)
            wc.hInstance = hinst
            wc.lpszClassName = self._name
            _user32.RegisterClassExW(ctypes.byref(wc))      # 0 if already registered
            self.hwnd = _user32.CreateWindowExW(self.EX, self._name, self._name,
                                                self.WS_POPUP, 0, 0, 1, 1,
                                                None, None, hinst, None)
        except Exception:
            self.hwnd = None
        self._ready.set()
        if not self.hwnd:
            return
        msg = wt.MSG()
        while True:
            while _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):   # PM_REMOVE
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
            try:
                cmd = self._q.get(timeout=0.03)
            except queue.Empty:
                continue
            # only the newest show matters
            while cmd[0] == "show" and not self._q.empty():
                nxt = self._q.get_nowait()
                cmd = nxt
            try:
                if cmd[0] == "show":
                    self._paint(*cmd[1:])
                elif cmd[0] == "hide":
                    if self.visible:
                        _user32.ShowWindow(self.hwnd, 0)             # SW_HIDE
                        self.visible = False
                elif cmd[0] == "close":
                    _user32.DestroyWindow(self.hwnd)
                    self.hwnd, self.visible = None, False
                    return
            except Exception:
                pass

    def _paint(self, img, x, y):
        key = (id(img), x, y)
        if key != self._shown:
            self._shown, self._img = key, img     # keep it alive: ids get reused
            w, h = img.size
            bmi = _BITMAPINFOHEADER(ctypes.sizeof(_BITMAPINFOHEADER), w, -h, 1, 32, 0,
                                    0, 0, 0, 0, 0)
            screen = _user32.GetDC(None)
            mem = _gdi32.CreateCompatibleDC(screen)
            bits = ctypes.c_void_p()
            dib = _gdi32.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits),
                                          None, 0)
            try:
                data = _bgra_premultiplied(img)
                ctypes.memmove(bits, data, len(data))
                old = _gdi32.SelectObject(mem, dib)
                blend = _BLENDFUNCTION(0, 0, 255, 1)                 # AC_SRC_ALPHA
                _user32.UpdateLayeredWindow(self.hwnd, screen, ctypes.byref(wt.POINT(x, y)),
                                            ctypes.byref(wt.SIZE(w, h)), mem,
                                            ctypes.byref(wt.POINT(0, 0)), 0,
                                            ctypes.byref(blend), 2)  # ULW_ALPHA
                _gdi32.SelectObject(mem, old)
            finally:
                _gdi32.DeleteObject(dib)
                _gdi32.DeleteDC(mem)
                _user32.ReleaseDC(None, screen)
        if not self.visible:
            _user32.ShowWindow(self.hwnd, 4)                         # SW_SHOWNOACTIVATE
            self.visible = True
        # stay above the game window (it may itself be topmost when fullscreen)
        _user32.SetWindowPos(self.hwnd, wt.HWND(-1), 0, 0, 0, 0,
                             0x0001 | 0x0002 | 0x0010)               # NOSIZE|NOMOVE|NOACTIVATE


_SPELL_RAW = re.compile(r"Summoner([A-Za-z]+?)(?:_DisplayName|$)")


def spell_ids(p, spell_img):
    """Summoner spell ids for a live player entry. spell_img is the
    {id: 'SummonerFlash'} table; any Smite variant counts as Smite (11)."""
    out = []
    by_name = {v.lower(): k for k, v in spell_img.items()}
    for key in ("summonerSpellOne", "summonerSpellTwo"):
        sp = (p.get("summonerSpells") or {}).get(key) or {}
        raw = f"{sp.get('rawDisplayName') or ''} {sp.get('displayName') or ''}"
        if "smite" in raw.lower():
            out.append(11)
            continue
        m = _SPELL_RAW.search(raw)
        sid = by_name.get(("summoner" + m.group(1)).lower()) if m else None
        if sid is None:
            disp = str(sp.get("displayName") or "").replace(" ", "").lower()
            sid = by_name.get("summoner" + disp)
        if sid:
            out.append(sid)
    return out
