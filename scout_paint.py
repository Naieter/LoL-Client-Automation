"""The painted Scouting page.

The Scouting tab used to tear down and rebuild dozens of Tk widgets every time
a player's data arrived (about twenty times a game), so the list blinked.
Now the whole page is painted with Pillow into one picture and swapped in at
once: nothing on screen is destroyed, so nothing blinks. Cards are cached by
their content, so a refresh only repaints the cards that changed.

Pure Pillow: no Tk and no network. Pictures (champion icons, splash art,
summoner spells) come from an `assets` object with icon(cid), splash(cid) and
spell(sid), each returning a local file path or None.

The page model is plain data built by lol_tool (see _scout_card_model):

    {"width": px, "scale": 1.0, "mode": "empty" | "list" | "teams",
     "empty": "text", "hint": "text" | None, "bans": {...} | None,
     "picks": {"items", "sub", "note", "empty"} | None,  # your pick, champ select
     "cards": [card, ...]                       # mode "list"
     "teams": {"ally": "avg Gold II", "enemy": "..."},
     "rows": [(ally card|None, enemy card|None, lane|None), ...]}  # mode "teams"
"""
import math
import re

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFont, ImageOps

# ── palette (mirrors lol_tool's theme) ───────────────────────────────────────
BG = "#0a141f"
CARD = "#0d1a28"
PANEL = "#0f1c2b"
EDGE = "#1d3048"
GOLD = "#c8aa6e"
WHITE = "#f0e6d2"
TEXT = "#cdd6e0"
MUTED = "#7a8ba0"
FAINT = "#586a7c"
GOOD = "#2bd1a4"
BAD = "#f1786c"
NOTE = "#a7b6c6"
ALLY = "#3d9be9"
ENEMY = "#e8574b"

TIER_COLORS = {
    "IRON": "#8c7f78", "BRONZE": "#b5765a", "SILVER": "#a9b4c0",
    "GOLD": "#e0b252", "PLATINUM": "#46c3b2", "EMERALD": "#35c47a",
    "DIAMOND": "#7d9cf0", "MASTER": "#bf6ee6", "GRANDMASTER": "#ec5a4f",
    "CHALLENGER": "#f6d27e",
}
LANES = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
LANE_LABEL = {"TOP": "TOP", "JUNGLE": "JUNGLE", "MIDDLE": "MID",
              "BOTTOM": "BOT", "UTILITY": "SUPPORT"}
KIND_COLOR = {"weak": BAD, "strong": GOOD, "info": NOTE}
KIND_TITLE = {"weak": ("WEAK SPOTS", "WEAK"), "strong": ("STRENGTHS", "STRONG"),
              "info": ("NOTES", "NOTES")}
# What a card shows at each detail level, least first. The page uses the
# richest level at which everything fits the window without scrolling.
#   P: portrait size · stats: None / one "inline" line / "tiles"
#   rows: None / "mixed" (one row, weak spots first) / (weak, strong, notes) rows
LEVELS = (
    {"P": 40, "stats": None,     "pool": False, "rows": None},         # who, rank, form
    {"P": 40, "stats": "inline", "pool": False, "rows": None},         # + key numbers
    {"P": 40, "stats": "inline", "pool": False, "rows": "mixed"},      # + top tags
    {"P": 40, "stats": "inline", "pool": False, "rows": (1, 1, 0)},    # weak / strong rows
    {"P": 40, "stats": "inline", "pool": False, "rows": (1, 1, 1)},    # + notes
    {"P": 54, "stats": "tiles",  "pool": True,  "rows": (2, 1, 1)},    # tiles + pool line
    {"P": 54, "stats": "tiles",  "pool": True,  "rows": (2, 2, 1)},
    {"P": 56, "stats": "tiles",  "pool": True,  "rows": (3, 2, 2), "detail": True},
)
MAX_LEVEL = len(LEVELS) - 1
WIDE_CARD = 600          # px (at 96 dpi): narrower cards are "compact"
# A big window zooms the whole page (text, pictures, spacing) rather than
# spreading small text over empty space: the biggest zoom at which at least
# ZOOM_FLOOR_LEVEL still fits wins (full screen at 1440p ≈ 1.7×, 2026-12-11:
# "The writing on the scouting report is too small … expect full screen").
ZOOM_FLOOR_LEVEL = 4     # weak / strong / notes rows and a line of numbers
ZOOM_MAX = 2.2
ZOOM_STEP = 0.05
# the narrowest page (in 96-dpi px) each layout needs before cards go compact
ZOOM_MIN_WIDTH = {"teams": 2 * WIDE_CARD + 52, "list": WIDE_CARD + 20}
COMPACT_TILES = ("KDA", "DEATHS <10M", "GOLD @15", "KILL PART.")
INLINE_LABEL = {"DEATHS <10M": "Early deaths", "GOLD @15": "Gold@15", "KILL PART.": "KP",
                "FB GIVEN": "FB given", "CS @10": "CS@10", "DMG SHARE": "Dmg",
                "VISION/MIN": "Vision"}
MOOD_COLOR = {"good": GOOD, "bad": BAD}

_FONT_FILES = {"r": "segoeui.ttf", "s": "seguisb.ttf", "b": "segoeuib.ttf"}


def rgba(c, a=255):
    if isinstance(c, tuple):
        return c if len(c) == 4 else (c[0], c[1], c[2], a)
    c = c.lstrip("#")
    return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16), a)


def _split_glyph(txt):
    """('🎁', 'Gives first blood') when the text leads with a glyph token."""
    head, _, rest = str(txt).partition(" ")
    if rest and any(ord(c) > 0x2000 for c in head):
        return head, rest.lstrip()
    return None, str(txt)


def _aa_mask(size, draw, ss=4):
    """An anti-aliased L mask: `draw(ImageDraw, ss)` paints at ss× size."""
    w, h = size
    big = Image.new("L", (max(1, w * ss), max(1, h * ss)), 0)
    draw(ImageDraw.Draw(big), ss)
    return big.resize((max(1, w), max(1, h)), Image.LANCZOS)


def _rr_mask(w, h, r):
    return _aa_mask((w, h), lambda d, ss: d.rounded_rectangle(
        (0, 0, w * ss - 1, h * ss - 1), max(0, r * ss), fill=255))


def _fill(img, xy, mask, color):
    """Composite `color` through `mask` onto RGBA `img` at xy."""
    col = rgba(color)
    tile = Image.new("RGBA", mask.size, col[:3] + (0,))
    tile.putalpha(mask if col[3] == 255 else mask.point(lambda v: v * col[3] // 255))
    x, y = int(xy[0]), int(xy[1])
    if x < 0 or y < 0:
        tile = tile.crop((max(0, -x), max(0, -y), tile.width, tile.height))
        x, y = max(0, x), max(0, y)
    img.alpha_composite(tile, (x, y))


class ScoutPainter:
    """Paints the Scouting page. One instance per paint thread (its caches
    are not locked)."""

    def __init__(self, assets=None, scale=1.0):
        self.assets = assets
        self.s = 1.0
        self._fonts, self._glyphs, self._files = {}, {}, {}
        self._icons, self._banners, self._lanes = {}, {}, {}
        self._layers, self._cards = {}, {}
        self._level = MAX_LEVEL   # detail level of the last page
        self.hits = []            # hover spots of the last page
        self.set_scale(scale)

    # ── basics ────────────────────────────────────────────────────────────────
    def set_scale(self, scale):
        """Zoom. Pictures are cached by their pixel size and text layouts by
        zoom, so trying a few zooms per page keeps what was already drawn."""
        self.s = max(0.75, min(3.0, float(scale or 1.0)))
        for c in (self._glyphs, self._icons, self._banners, self._lanes):
            if len(c) > 600:
                c.clear()

    def forget_images(self):
        """Drop pictures that were missing, so new downloads show up."""
        self._icons.clear()
        self._banners.clear()
        self._layers.clear()
        self._cards.clear()
        self._files = {k: v for k, v in self._files.items() if v is not None}

    def px(self, v):
        return int(round(v * self.s))

    def font(self, weight, size):
        key = (weight, size, self.s)
        f = self._fonts.get(key)
        if f is None:
            try:
                f = ImageFont.truetype(_FONT_FILES[weight], max(6, self.px(size)))
            except OSError:
                f = ImageFont.load_default(max(6, self.px(size)))
            self._fonts[key] = f
        return f

    @staticmethod
    def tw(text, font):
        return font.getlength(text)

    def fit(self, text, font, maxw):
        """`text`, cut with an ellipsis to fit `maxw` pixels."""
        text = str(text)
        if maxw <= 0:
            return ""
        if self.tw(text, font) <= maxw:
            return text
        while text and self.tw(text + "…", font) > maxw:
            text = text[:-1]
        return (text.rstrip() + "…") if text else ""

    def wrap(self, text, font, maxw, max_lines=3):
        words, lines, cur = str(text).split(), [], ""
        for w in words:
            nxt = (cur + " " + w).strip()
            if self.tw(nxt, font) <= maxw or not cur:
                cur = nxt
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            lines[-1] = self.fit(lines[-1] + " …", font, maxw)
        return [self.fit(l, font, maxw) for l in lines]

    def _open(self, kind, ident):
        """A local picture from the assets, as RGBA, or None."""
        key = (kind, ident)
        if key in self._files and self._files[key] is not None:
            return self._files[key]
        im = None
        fn = getattr(self.assets, kind, None) if self.assets else None
        if fn and ident:
            try:
                path = fn(ident)
                if path:
                    im = Image.open(path)
                    im.load()
                    im = im.convert("RGBA")
                    if kind == "splash" and im.width > 960:   # keep memory down
                        im = im.resize((960, round(im.height * 960 / im.width)),
                                       Image.LANCZOS)
            except Exception:
                im = None
        self._files[key] = im
        return im

    def glyph(self, g, size, color):
        """An emoji as a size×size RGBA picture (monochrome ones tinted)."""
        key = (g, size, color)
        if key in self._glyphs:
            return self._glyphs[key]
        out = None
        try:
            fnt = ImageFont.truetype("seguiemj.ttf", size)
            im = Image.new("RGBA", (size * 3, size * 3), (0, 0, 0, 0))
            ImageDraw.Draw(im).text((size, size), g, font=fnt, embedded_color=True)
            box = im.getbbox()
            if box:
                im = im.crop(box)
                px = [p for p in im.getdata() if p[3] > 0]
                if px and max(max(p[:3]) - min(p[:3]) for p in px) <= 24:
                    tint = Image.new("RGBA", im.size, rgba(color))
                    tint.putalpha(im.getchannel("A"))
                    im = tint
                im.thumbnail((size, size), Image.LANCZOS)
                out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
                out.alpha_composite(im, ((size - im.width) // 2, (size - im.height) // 2))
        except Exception:
            out = None
        self._glyphs[key] = out
        return out

    # ── drawn shapes ──────────────────────────────────────────────────────────
    def rrect(self, img, box, r, fill, outline=None, width=1):
        x0, y0, x1, y1 = (int(round(v)) for v in box)
        w, h = x1 - x0, y1 - y0
        if w <= 0 or h <= 0:
            return
        outer = _rr_mask(w, h, r)
        if outline:
            iw, ih = w - 2 * width, h - 2 * width
            inner = Image.new("L", (w, h), 0)
            if iw > 0 and ih > 0:
                inner.paste(_rr_mask(iw, ih, max(0, r - width)), (width, width))
            _fill(img, (x0, y0), ImageChops.subtract(outer, inner), outline)
            if fill and iw > 0 and ih > 0:
                _fill(img, (x0, y0), inner, fill)
        elif fill:
            _fill(img, (x0, y0), outer, fill)

    def lane_icon(self, lane, size, color=GOLD, dim=None):
        """Lane symbol drawn from shapes: top/bot are the map corner, mid the
        diagonal, jungle three claw marks, support a shield."""
        key = (lane, size, color, dim)
        if key in self._lanes:
            return self._lanes[key]
        ss = 4
        n = size * ss
        im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        hi = rgba(color)
        lo = rgba(dim or color, 95 if not dim else 255)
        P = lambda pts: [(x * n, y * n) for x, y in pts]
        if lane in ("TOP", "BOTTOM"):
            d.rounded_rectangle((.40 * n, .40 * n, .92 * n, .92 * n), .08 * n, fill=lo)
            d.polygon(P([(.08, .08), (.88, .08), (.72, .24), (.24, .24),
                         (.24, .72), (.08, .88)]), fill=hi)
            d.rectangle((.32 * n, .32 * n, .52 * n, .52 * n), fill=hi)
            if lane == "BOTTOM":
                im = im.rotate(180)
        elif lane == "MIDDLE":
            d.polygon(P([(.08, .08), (.56, .08), (.08, .56)]), fill=lo)
            d.polygon(P([(.92, .92), (.44, .92), (.92, .44)]), fill=lo)
            d.polygon(P([(.10, .74), (.74, .10), (.90, .10), (.90, .26),
                         (.26, .90), (.10, .90)]), fill=hi)
        elif lane == "JUNGLE":
            for cx, col in ((.27, lo), (.50, hi), (.73, lo)):
                d.polygon(P([(cx + .17, .05), (cx + .09, .50), (cx - .11, .95),
                             (cx - .04, .46)]), fill=hi if col is hi else rgba(color, 190))
        elif lane == "UTILITY":
            d.polygon(P([(.50, .05), (.90, .19), (.85, .55), (.50, .95),
                         (.15, .55), (.10, .19)]), fill=hi)
            d.rectangle((.44 * n, .26 * n, .56 * n, .70 * n), fill=(0, 0, 0, 0))
            d.rectangle((.28 * n, .40 * n, .72 * n, .52 * n), fill=(0, 0, 0, 0))
        im = im.resize((size, size), Image.LANCZOS)
        self._lanes[key] = im
        return im

    def crest(self, size, color):
        """Small hexagon gem in the tier colour."""
        def draw(d, ss):
            n = size * ss
            pts = [(n * .5, 0), (n * .93, n * .25), (n * .93, n * .75),
                   (n * .5, n), (n * .07, n * .75), (n * .07, n * .25)]
            d.polygon(pts, fill=255)
        m = _aa_mask((size, size), draw)
        im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        _fill(im, (0, 0), m, color)
        hl = _aa_mask((size, size), lambda d, ss: d.polygon(
            [(size * ss * .5, size * ss * .18), (size * ss * .78, size * ss * .34),
             (size * ss * .5, size * ss * .5), (size * ss * .22, size * ss * .34)], fill=255))
        _fill(im, (0, 0), hl, (255, 255, 255, 90))
        return im

    # ── champion pictures ─────────────────────────────────────────────────────
    def portrait(self, cid, size, ring, note="", radius=None, ring_w=None):
        """Rounded-square champion portrait with a coloured ring. note:
        'hover' = faded (not locked yet), 'main' = desaturated (their main,
        not a pick). A dark tile with '?' when there's no picture."""
        ring_w = ring_w if ring_w is not None else max(2, self.px(2))
        radius = radius if radius is not None else int(size * 0.22)
        key = ("p", cid, size, ring, note, radius, ring_w)
        if key in self._icons:
            return self._icons[key]
        out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        self.rrect(out, (0, 0, size, size), radius, None, outline=ring)
        inner = size - 2 * ring_w
        src = self._open("icon", cid) if cid else None
        mask = _rr_mask(inner, inner, max(0, radius - ring_w))
        if src is not None:
            zoom = 0.08                                       # trim the icon's edge
            bw, bh = src.size
            src = src.crop((bw * zoom, bh * zoom, bw * (1 - zoom), bh * (1 - zoom)))
            pic = src.resize((inner, inner), Image.LANCZOS)
            if note == "main":
                grey = ImageOps.grayscale(pic).convert("RGBA")
                pic = Image.blend(pic, grey, 0.55)
                pic = ImageEnhance.Brightness(pic).enhance(0.8)
            a = mask if note != "hover" else mask.point(lambda v: v * 150 // 255)
            pic.putalpha(ImageChops.multiply(pic.getchannel("A"), a))
            bg = Image.new("RGBA", (inner, inner), (0, 0, 0, 0))
            _fill(bg, (0, 0), mask, "#07101a")
            bg.alpha_composite(pic)
            out.alpha_composite(bg, (ring_w, ring_w))
        else:
            _fill(out, (ring_w, ring_w), mask, "#122235")
            f = self.font("b", 18 * size / max(1, self.px(56)))
            ImageDraw.Draw(out).text((size / 2, size / 2), "?", font=f,
                                     fill=rgba(FAINT), anchor="mm")
        self._icons[key] = out
        return out

    def round_icon(self, kind, ident, size, radius=None):
        """Small rounded picture (pool champion / summoner spell)."""
        key = ("r", kind, ident, size, radius)
        if key in self._icons:
            return self._icons[key]
        src = self._open(kind, ident)
        out = None
        if src is not None:
            z = 0.07 if kind == "icon" else 0.0
            bw, bh = src.size
            pic = src.crop((bw * z, bh * z, bw * (1 - z), bh * (1 - z))).resize(
                (size, size), Image.LANCZOS)
            if radius is None:
                m = _aa_mask((size, size), lambda d, ss: d.ellipse(
                    (0, 0, size * ss - 1, size * ss - 1), fill=255))
            else:
                m = _rr_mask(size, size, radius)
            pic.putalpha(ImageChops.multiply(pic.getchannel("A"), m))
            out = pic
        self._icons[key] = out
        return out

    def banner(self, cid, w, h):
        """The champion's splash art, darkened and faded in from the left and
        out at the bottom — the backdrop of a card's header."""
        key = (cid, w, h)
        if key in self._banners:
            return self._banners[key]
        src = self._open("splash", cid)
        out = None
        if src is not None and w > 0 and h > 0:
            sc = max(w / src.width, h / src.height)
            rs = src.resize((max(w, math.ceil(src.width * sc)),
                             max(h, math.ceil(src.height * sc))), Image.LANCZOS)
            top = int((rs.height - h) * 0.26)
            left = int((rs.width - w) * 0.5)
            pic = rs.crop((left, top, left + w, top + h)).convert("RGB")
            pic = ImageEnhance.Brightness(pic).enhance(0.78).convert("RGBA")
            ramp = Image.linear_gradient("L").rotate(90).resize((w, h))   # 0 left → 255 right
            ramp = ramp.point(lambda v: min(255, int(v * 1.5)))
            fade = Image.linear_gradient("L").resize((w, h)).point(
                lambda v: 255 if v < 150 else max(0, 255 - (v - 150) * 255 // 105))
            alpha = ImageChops.multiply(ramp, fade).point(lambda v: v * 120 // 255)
            pic.putalpha(alpha)
            out = pic
        self._banners[key] = out
        return out

    # ── text helpers ──────────────────────────────────────────────────────────
    def text(self, img, xy, txt, font, color, anchor="ls"):
        ImageDraw.Draw(img).text(xy, txt, font=font, fill=rgba(color), anchor=anchor)
        return self.tw(txt, font)

    # ── a player card ─────────────────────────────────────────────────────────
    def _tag_items(self, c, kind, shown_tiles, detail, tips=False):
        """[text] of one tag group: a tag that only restates a tile on show is
        dropped; without `detail` the '(4 of 10)' / '— …' tails go. With
        `tips`, [(text, (full text, why))] for the hover box."""
        out = []
        for it in (c.get("groups") or {}).get(kind) or []:
            if isinstance(it, str):
                text, tile, why = it, None, ""
            else:
                text, tile = it[0], it[1]
                why = it[2] if len(it) > 2 else ""
            if tile and tile in shown_tiles:
                continue
            full = str(text)
            if not detail:
                text = re.sub(r" \([^)]*\)$", "", full.split(" — ")[0])
            out.append((text, (full, why)) if tips else text)
        return out

    def _pill_rows(self, layer, x0, x1, y, items, max_rows, tf, pill_h, G, hits=None):
        """Pills [(text, colour[, (full text, why)])] flowed left→right from
        (x0, y), wrapping up to `max_rows`; what doesn't fit collapses into a
        '+N' pill. Each pill's box and tip go into `hits` (for hovering).
        Returns the number of rows used."""
        s = self.px
        px_, row = x0, 1

        def more_pill(i, x, y):
            w = self._pill(layer, x, y, f"+{len(items) - i}", None, FAINT, tf, pill_h, faint=True)
            if hits is not None:
                rest = [(it[2] if len(it) > 2 and it[2] else (it[0], "")) for it in items[i:]]
                hits.append((x, y, x + w, y + pill_h, f"{len(rest)} more",
                             "\n\n".join(_split_glyph(full)[1] + (f": {why}" if why else "")
                                          for full, why in rest)))
        for i, it in enumerate(items):
            txt, color = it[0], it[1]
            tip = it[2] if len(it) > 2 else None
            g, body = _split_glyph(txt)
            gi = self.glyph(g, G, color) if g else None
            if g and gi is None:
                body = txt
            extra = s(16) + (G + s(5) if gi else 0)
            pw = self.tw(body, tf) + extra
            more = len(items) - i
            if px_ > x0 and px_ + pw > x1:                      # next row
                if row == max_rows:
                    more_pill(i, px_, y)
                    break
                row += 1
                y += pill_h + s(4)
                px_ = x0
            # the last row keeps room for a "+N" pill when more follow
            reserve = s(38) if (row == max_rows and more > 1) else 0
            if px_ > x0 and px_ + pw + reserve > x1:
                more_pill(i, px_, y)
                break
            room = x1 - px_ - reserve
            if pw > room:                                       # too long: cut it
                body = self.fit(body, tf, room - extra)
            w = self._pill(layer, px_, y, body, gi, color, tf, pill_h)
            if hits is not None and tip:
                hits.append((px_, y, px_ + w, y + pill_h, _split_glyph(tip[0])[1], tip[1]))
            px_ += self.tw(body, tf) + extra + s(5)
        return row

    def _card_layer(self, c, w, level=MAX_LEVEL):
        """(content RGBA, natural height, header height) — the card's text and
        pictures on a transparent layer, laid out top to bottom, showing what
        detail level `level` allows (see LEVELS)."""
        level = max(0, min(MAX_LEVEL, int(level)))
        key = (repr(c), w, level, self.s)
        hit = self._layers.get(key)
        if hit:
            return hit
        L = LEVELS[level]
        s = self.px
        compact = w < s(WIDE_CARD)
        layer = Image.new("RGBA", (w, s(900)), (0, 0, 0, 0))
        hits = []                                  # (x0, y0, x1, y1, title, why)
        small_lv = level < 5
        pad = s(7) if small_lv else s(10 if compact else 13)
        x = s(3) + pad
        y = pad
        team = GOLD if c.get("me") else (ALLY if c.get("ally") else ENEMY)

        # portrait + lane badge
        P = s(L["P"] + (0 if compact or level < 4 else 6))
        if c.get("bot"):
            port = self.portrait(c.get("cid") or 0, P, rgba(team, 200), "main")
            layer.alpha_composite(port, (x, y))
            g = self.glyph("🤖", max(8, P // 2 if not c.get("cid") else P // 3), MUTED)
            if g and not c.get("cid"):
                self.rrect(layer, (x + s(3), y + s(3), x + P - s(3), y + P - s(3)), s(8), "#122235")
                layer.alpha_composite(g, (x + (P - g.width) // 2, y + (P - g.height) // 2))
            elif g:
                layer.alpha_composite(g, (x + s(2), y + s(2)))
        else:
            port = self.portrait(c.get("cid") or 0, P, rgba(team, 235), c.get("champ_note", ""))
            layer.alpha_composite(port, (x, y))
            if c.get("champ_note") == "main" and P >= s(48):
                f = self.font("b", 7)
                tw = int(self.tw("MAIN", f)) + s(8)
                self.rrect(layer, (x + (P - tw) // 2, y + P - s(13), x + (P + tw) // 2, y + P - s(1)),
                           s(4), rgba("#07101a", 230))
                self.text(layer, (x + P // 2, y + P - s(7)), "MAIN", f, GOLD, "mm")
        if c.get("lane"):
            B = s(22 if P >= s(48) else 18)
            bx, by = x + P - B + s(6), y + P - B + s(5)
            if c.get("champ_note") == "main":
                by = y - s(4)
            self.rrect(layer, (bx, by, bx + B, by + B), B // 2, "#08111b",
                       outline=rgba(GOLD, 210), width=max(1, s(1.4)))
            ic = self.lane_icon(c["lane"], int(B * 0.64), GOLD)
            layer.alpha_composite(ic, (bx + (B - ic.width) // 2, by + (B - ic.height) // 2))

        # summoner spells, stacked beside the portrait
        tx = x + P + s(9)
        spells = [sp for sp in (c.get("spells") or []) if sp][:2]
        if spells:
            SP = min(s(21), (P - s(2)) // 2)
            gap = (P - 2 * SP) // 2 if P > 2 * SP else s(2)
            for i, sid in enumerate(spells):
                ic = self.round_icon("spell", sid, SP, radius=s(4))
                sy = y + i * (SP + gap) + (gap // 2 if i == 0 else 0)
                if ic is not None:
                    layer.alpha_composite(ic, (tx, sy))
                else:
                    self.rrect(layer, (tx, sy, tx + SP, sy + SP), s(4), PANEL)
            tx += SP + s(9)
        right = w - pad

        # line 1: name #tag ……… ◆ Gold II 41 LP
        y1 = y + s(16)
        rank = c.get("rank") or {}
        rx = right
        if rank.get("lp"):
            f = self.font("r", 10.5)
            rx -= self.tw(rank["lp"], f)
            self.text(layer, (rx, y1), rank["lp"], f, MUTED)
            rx -= s(5)
        if rank.get("label"):
            tcol = TIER_COLORS.get(rank.get("tier", ""), MUTED)
            f = self.font("b", 12 if compact else 13)
            lw = self.tw(rank["label"], f)
            rx -= lw
            self.text(layer, (rx, y1), rank["label"], f, tcol if rank.get("tier") else MUTED)
            if rank.get("tier"):
                cs = s(12)
                rx -= cs + s(5)
                layer.alpha_composite(self.crest(cs, tcol), (int(rx), y1 - cs + s(1)))
        name_f = self.font("b", 13.5 if compact else 15)
        tag_f = self.font("r", 10)
        room = rx - tx - s(10)
        name = self.fit(c.get("name", ""), name_f, room)
        nw = self.text(layer, (tx, y1), name, name_f, WHITE)
        if c.get("tag") and name == c.get("name"):
            tag = "#" + c["tag"]
            if self.tw(tag, tag_f) <= room - nw - s(4):     # whole or not at all
                self.text(layer, (tx + nw + s(4), y1), tag, tag_f, FAINT)

        # line 2: recent form ……… 44% WR · 109 games
        y2 = y1 + s(19)
        state = c.get("state")
        small = self.font("r", 10 if compact else 10.5)
        if c.get("bot"):
            self.text(layer, (tx, y2), "Bot — free win", self.font("s", 11), MUTED)
        elif state == "fetching":
            self.text(layer, (tx, y2), "Looking them up…", small, FAINT)
        else:
            sub = rank.get("sub_short" if compact else "sub") or ""
            form = c.get("form") or []
            sw = self.tw(sub, small) if sub else 0
            # the form squares come first; the win rate goes when they'd touch
            if sub and form and tx + len(form) * s(10.5) + s(54) + sw > right:
                sub, sw = "", 0
            if sub:
                self.text(layer, (right - sw, y2), sub, small, MUTED)
            fx = tx
            if form:
                q, g = s(8), s(2.5)
                limit = max(0, int((right - sw - s(12) - tx - s(46)) // (q + g)))
                for won in form[:limit]:
                    self.rrect(layer, (fx, y2 - q - s(1), fx + q, y2 - s(1)), s(2),
                               GOOD if won else BAD)
                    fx += q + g
                wins = sum(1 for v in form if v)
                rec = f"{wins}W {len(form) - wins}L"
                fx += s(4) + self.text(layer, (fx + s(4), y2), rec, self.font("s", 10), TEXT)
            pool = c.get("pool") or []
            if not L["pool"] and pool:              # wide cards: pool on this line
                I, px_ = s(16), fx + s(16)
                fw, fg = self.font("b", 9.5), self.font("r", 9)
                for ent in pool:
                    wr, gm = f"{ent['wr']:.0%}", f"({ent['games']})"
                    need = I + s(3) + self.tw(wr, fw) + s(3) + self.tw(gm, fg)
                    if px_ + need > right - sw - s(14):
                        break
                    ic = self.round_icon("icon", ent.get("cid"), I)
                    if ic is not None:
                        layer.alpha_composite(ic, (int(px_), y2 - I + s(3)))
                    col = GOOD if ent["wr"] >= 0.55 and ent["games"] >= 5 else (
                        BAD if ent["wr"] < 0.45 and ent["games"] >= 5 else TEXT)
                    bx = px_ + I + s(3)
                    bx += self.text(layer, (bx, y2), wr, fw, col) + s(3)
                    self.text(layer, (bx, y2), gm, fg, FAINT)
                    px_ += need + s(12)
            if not form and state == "failed":
                self.text(layer, (tx, y2), "No data found", small, FAINT)

        # line 3: champion pool — icon + win rate (games)
        head_h = y + P + s(5)
        pool = c.get("pool") or []
        if L["pool"] and pool and not c.get("bot") and state != "fetching":
            y3 = y2 + s(8)
            I = s(20)
            px_ = tx
            fw, fg = self.font("b", 10), self.font("r", 9.5)
            for ent in pool:
                wr = f"{ent['wr']:.0%}"
                gm = f"({ent['games']})"
                need = I + s(4) + self.tw(wr, fw) + s(3) + self.tw(gm, fg) + s(10)
                if px_ + need - s(10) > right:
                    break
                ic = self.round_icon("icon", ent.get("cid"), I)
                if ic is not None:
                    layer.alpha_composite(ic, (int(px_), y3))
                else:
                    self.rrect(layer, (px_, y3, px_ + I, y3 + I), I // 2, PANEL)
                    self.text(layer, (px_ + I / 2, y3 + I / 2), (ent.get("name") or "?")[:1],
                              self.font("b", 9), MUTED, "mm")
                col = GOOD if ent["wr"] >= 0.55 and ent["games"] >= 5 else (
                    BAD if ent["wr"] < 0.45 and ent["games"] >= 5 else TEXT)
                bx = px_ + I + s(4)
                bx += self.text(layer, (bx, y3 + I / 2), wr, fw, col, "lm") + s(3)
                self.text(layer, (bx, y3 + I / 2), gm, fg, FAINT, "lm")
                px_ += need
            head_h = max(head_h, y3 + I + s(4))
        y = head_h + s(2)

        # how good they are on the champion they have: a gold-edged strip
        cl = c.get("champ_line") or None
        if cl and not c.get("bot") and state != "fetching":
            y = self._champ_strip(layer, cl, x, right, y, small_lv, hits)

        # the numbers: tiles, or one line of them when space is short
        stats = c.get("stats") or []
        if compact:
            stats = [t for t in stats if t[0] in COMPACT_TILES]
        shown_tiles = set()
        mode = L["stats"]
        basis = c.get("basis") or None             # [tile text, why] — which games
        if mode and stats and not c.get("bot"):
            shown_tiles = {lab for lab, _v, _m in stats}
            if basis:
                stats = [("BASED ON", basis[0], "basis")] + list(stats)
            if mode == "tiles":
                y += s(2)
                th = s(36 if compact else 40)
                gap = s(4)
                n = len(stats)
                tw_ = (right - x - gap * (n - 1)) / n
                lf = self.font("s", 7.5 if compact else 8)
                vf = self.font("b", 13 if compact else 15)
                for i, (lab, val, mood) in enumerate(stats):
                    x0 = x + i * (tw_ + gap)
                    if mood == "basis":
                        bf = self.font("b", 10 if compact else 11)
                        self.rrect(layer, (x0, y, x0 + tw_, y + th), s(5), rgba("#1a2a3c", 235),
                                   outline=rgba(GOLD, 110), width=1)
                        cx = x0 + tw_ / 2
                        self.text(layer, (cx, y + s(13)), self.fit(lab, lf, tw_ - s(6)), lf,
                                  FAINT, "ms")
                        self.text(layer, (cx, y + th - s(8)), self.fit(val, bf, tw_ - s(8)),
                                  bf, GOLD, "ms")
                        hits.append((x0, y, x0 + tw_, y + th, "Based on " + val, basis[1]))
                        continue
                    self.rrect(layer, (x0, y, x0 + tw_, y + th), s(5), rgba("#132538", 225))
                    if mood in MOOD_COLOR:
                        self.rrect(layer, (x0 + s(6), y, x0 + tw_ - s(6), y + s(2)), s(1),
                                   rgba(MOOD_COLOR[mood], 200))
                    cx = x0 + tw_ / 2
                    self.text(layer, (cx, y + s(13)), self.fit(lab, lf, tw_ - s(6)), lf, FAINT, "ms")
                    self.text(layer, (cx, y + th - s(7)), val, vf,
                              MOOD_COLOR.get(mood, WHITE), "ms")
                y += th + s(6)
            else:                                   # one line: "KDA 2.0  Early deaths 1.0 …"
                lh = s(16)
                lf, vf = self.font("s", 8.5), self.font("b", 10.5)
                sx, shown_tiles = x, set()
                for lab, val, mood in stats:
                    if mood == "basis":                 # "6 as Support" in gold
                        bw = self.text(layer, (sx, y + lh / 2), val, lf, GOLD, "lm")
                        hits.append((sx, y, sx + bw, y + lh, "Based on " + val, basis[1]))
                        sx += bw + s(12)
                        continue
                    short = INLINE_LABEL.get(lab, lab)
                    need = self.tw(short, lf) + s(4) + self.tw(val, vf)
                    if sx + need > right:
                        break
                    sx += self.text(layer, (sx, y + lh / 2), short, lf, FAINT, "lm") + s(4)
                    sx += self.text(layer, (sx, y + lh / 2), val, vf,
                                    MOOD_COLOR.get(mood, WHITE), "lm") + s(12)
                    shown_tiles.add(lab)
                y += lh + s(3)
        elif mode and c.get("loading_deep") and not c.get("bot") and state != "fetching":
            th = s(26) if mode == "tiles" else s(18)
            if mode == "tiles":
                self.rrect(layer, (x, y, right, y + th), s(5), rgba(PANEL, 200))
            self.text(layer, (x + (s(10) if mode == "tiles" else 0), y + th / 2),
                      "Reading their last 10 games from the League client…",
                      self.font("r", 9.5), FAINT, "lm")
            y += th + s(5)

        # tags: weak spots → strengths → notes
        rows = L["rows"]
        detail = bool(L.get("detail")) and not compact
        pill_h = s(18 if small_lv else (20 if compact else 22))
        tf = self.font("r", 9.5 if compact or small_lv else 10.5)
        G = s(12 if small_lv else (13 if compact else 14))
        shown = False
        if rows == "mixed":                       # one row, weak first, no headers
            items = [(t, KIND_COLOR[k], tip) for k in ("weak", "strong")
                     for t, tip in self._tag_items(c, k, shown_tiles, False, tips=True)]
            if items:
                shown = True
                self._pill_rows(layer, x, right, y, items, 1, tf, pill_h, G, hits)
                y += pill_h + s(3)
        elif rows:
            hf = self.font("b", 7.5)
            head_w = max(self.tw(KIND_TITLE[k][1 if compact else 0], hf) for k in KIND_TITLE) + s(10)
            for kind, max_rows in zip(("weak", "strong", "info"), rows):
                items = self._tag_items(c, kind, shown_tiles, detail, tips=True)
                if not items or not max_rows:
                    continue
                shown = True
                color = KIND_COLOR[kind]
                self.text(layer, (x, y + pill_h / 2), KIND_TITLE[kind][1 if compact else 0],
                          hf, color, "lm")
                used = self._pill_rows(layer, x + head_w, right, y,
                                       [(t, color, tip) for t, tip in items], max_rows, tf,
                                       pill_h, G, hits)
                y += used * (pill_h + s(4)) - (s(1) if small_lv else -s(1))
        if rows and not shown and c.get("msg"):
            self.text(layer, (x, y + s(10)), c["msg"], self.font("r", 9.5), FAINT)
            y += s(18)
        h = y + pad - s(3)
        out = (layer.crop((0, 0, w, h)), h, head_h, hits)
        if len(self._layers) > 240:
            self._layers.clear()
        self._layers[key] = out
        return out

    def _champ_strip(self, layer, cl, x, right, y, small_lv, hits):
        """'ON LUX  Main  Mastery 44 · 500k  Games 23 of 100  WR 61% …' —
        the verdict and the numbers behind it, each with a hover reason.
        Returns the y below it."""
        s = self.px
        lh = s(20 if small_lv else 25)
        self.rrect(layer, (x, y, right, y + lh), s(5), rgba("#0f1d2c", 235),
                   outline=rgba(GOLD, 95), width=1)
        tf = self.font("b", 8.5 if small_lv else 9.5)
        lf = self.font("s", 8.5 if small_lv else 9)
        vf = self.font("b", 10 if small_lv else 11.5)
        cy = y + lh / 2
        name = cl.get("name") or ""
        sx = x + s(8)
        title = self.fit(cl.get("title") or "", tf, max(s(30), (right - x) * 0.3))
        sx += self.text(layer, (sx, cy), title, tf, GOLD, "lm") + s(10)
        v = cl.get("verdict")
        if v:
            text, mood, why = v
            w_ = self.text(layer, (sx, cy), text, vf, MOOD_COLOR.get(mood, WHITE), "lm")
            hits.append((sx - s(3), y, sx + w_ + s(3), y + lh, f"{text} on {name}", why))
            sx += w_ + s(13)
        for lab, val, mood, why in cl.get("items") or []:
            need = self.tw(lab, lf) + s(4) + self.tw(val, vf)
            if sx + need > right - s(6):
                break
            x0 = sx
            sx += self.text(layer, (sx, cy), lab, lf, FAINT, "lm") + s(4)
            sx += self.text(layer, (sx, cy), val, vf, MOOD_COLOR.get(mood, WHITE), "lm")
            hits.append((x0 - s(3), y, sx + s(3), y + lh, f"{lab} on {name}: {val}", why))
            sx += s(12)
        return y + lh + s(5)

    def _pill(self, img, x, y, body, icon, color, font, h, faint=False):
        s = self.px
        w = self.tw(body, font) + s(16) + (icon.width + s(5) if icon else 0)
        self.rrect(img, (x, y, x + w, y + h), h // 2,
                   rgba(color, 18 if faint else 30), outline=rgba(color, 60 if faint else 85),
                   width=1)
        tx = x + s(8)
        if icon:
            img.alpha_composite(icon, (int(tx), int(y + (h - icon.height) / 2)))
            tx += icon.width + s(5)
        self.text(img, (tx, y + h / 2), body, font, color, "lm")
        return w

    def card(self, c, w, level=MAX_LEVEL, height=None):
        """A finished card picture (RGBA) — background, splash, accent, ring."""
        layer, nat_h, head_h, _hits = self._card_layer(c, w, level)
        h = max(nat_h, height or 0)
        key = (repr(c), w, level, h, self.s)
        hit = self._cards.get(key)
        if hit is not None:
            return hit
        s = self.px
        body = Image.new("RGBA", (w, h), rgba(CARD))
        # a faint lift at the top of the card
        lift = Image.linear_gradient("L").resize((w, h)).point(lambda v: max(0, 40 - v // 4))
        _fill(body, (0, 0), lift, "#1a2d45")
        if c.get("cid") and not c.get("bot"):
            bw = int(w * (0.66 if w < s(WIDE_CARD) else 0.55))
            ban = self.banner(c["cid"], bw, head_h + s(14))
            if ban is not None:
                body.alpha_composite(ban, (w - bw, 0))
        team = GOLD if c.get("me") else (ALLY if c.get("ally") else ENEMY)
        body.alpha_composite(Image.new("RGBA", (s(3), h), rgba(team, 230)), (0, 0))
        body.alpha_composite(layer, (0, 0))
        r = s(9)
        mask = _rr_mask(w, h, r)
        out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        out.paste(body, (0, 0), mask)
        bw_ = max(1, s(1.3 if c.get("me") else 1))
        inner = Image.new("L", (w, h), 0)
        inner.paste(_rr_mask(w - 2 * bw_, h - 2 * bw_, max(0, r - bw_)), (bw_, bw_))
        ring = ImageChops.subtract(mask, inner)
        _fill(out, (0, 0), ring, rgba(GOLD, 200) if c.get("me") else EDGE)
        if len(self._cards) > 80:
            self._cards.clear()
        self._cards[key] = out
        return out

    # ── page sections ─────────────────────────────────────────────────────────
    def _bans_block(self, b, W, level=MAX_LEVEL):
        """BAN SUGGESTIONS: up to five champions side by side. Smaller levels
        drop the reasons, then shrink the portraits."""
        s = self.px
        items = b.get("items") or []
        blocks = []
        hdr = Image.new("RGBA", (W, s(22)), (0, 0, 0, 0))
        tw = self.text(hdr, (0, s(15)), "BAN SUGGESTIONS", self.font("b", 10.5), ENEMY)
        if b.get("note"):
            self.text(hdr, (tw + s(10), s(15)), self.fit(b["note"], self.font("r", 9.5), W - tw - s(12)),
                      self.font("r", 9.5), FAINT)
        blocks.append(hdr)
        if not items:
            line = Image.new("RGBA", (W, s(22)), (0, 0, 0, 0))
            self.text(line, (0, s(14)), b.get("empty") or "", self.font("r", 10), FAINT)
            blocks.append(line)
            return blocks
        why_lines = 3 if level >= 6 else (2 if level >= 5 else (1 if level >= 3 else 0))
        n = len(items)
        gap = s(8)
        cw = int((W - gap * (n - 1)) / n)
        why_f = self.font("r", 9.5)
        P = s(44 if level >= 5 else 32)
        lines = [self.wrap(e.get("why", ""), why_f, cw - s(20), why_lines) if why_lines else []
                 for e in items]
        ch = s(10) + P + s(10) + (max(len(l) for l in lines) * s(15) + s(6) if why_lines else 0)
        row = Image.new("RGBA", (W, ch), (0, 0, 0, 0))
        for i, e in enumerate(items):
            x0 = i * (cw + gap)
            self.rrect(row, (x0, 0, x0 + cw, ch), s(8), CARD, outline=rgba(ENEMY, 120), width=1)
            port = self.portrait(e.get("cid") or 0, P, rgba(ENEMY, 230))
            row.alpha_composite(port, (x0 + s(10), s(10)))
            nb = s(18)
            self.rrect(row, (x0 + s(4), s(4), x0 + s(4) + nb, s(4) + nb), nb // 2, ENEMY)
            self.text(row, (x0 + s(4) + nb / 2, s(4) + nb / 2), str(i + 1),
                      self.font("b", 9), WHITE, "mm")
            tx = x0 + s(10) + P + s(8)
            nf = self.font("b", 11.5)
            ny = s(10) + P // 2 - s(1)
            self.text(row, (tx, ny), self.fit(e.get("name", ""), nf, x0 + cw - tx - s(8)), nf, GOLD)
            bar_w = x0 + cw - tx - s(10)
            if bar_w > s(20):
                self.rrect(row, (tx, ny + s(6), tx + bar_w, ny + s(11)), s(2), PANEL)
                self.rrect(row, (tx, ny + s(6), tx + max(s(5), bar_w * e.get("frac", 0)), ny + s(11)),
                           s(2), ENEMY)
            ly = s(10) + P + s(16)
            for ln in lines[i]:
                self.text(row, (x0 + s(10), ly), ln, why_f, MUTED)
                ly += s(15)
        blocks.append(row)
        return blocks

    def _picks_block(self, b, W, level=MAX_LEVEL):
        """PICK SUGGESTIONS: up to four champions side by side, best first,
        each with its total, the parts that moved it (Lane +4 · You -3 …) and,
        with room, the reasons. Returns [(picture, hits)]; hovering a tile
        shows every part with its reason."""
        s = self.px
        items = b.get("items") or []
        out = []
        hdr = Image.new("RGBA", (W, s(22)), (0, 0, 0, 0))
        tw = self.text(hdr, (0, s(15)), "PICK SUGGESTIONS", self.font("b", 10.5), GOOD)
        x = tw + s(10)
        if b.get("sub"):
            sf = self.font("s", 10)
            x += self.text(hdr, (x, s(15)), self.fit(b["sub"], sf, W - x - s(4)), sf, GOLD) + s(10)
        if b.get("note") and W - x > s(60):
            self.text(hdr, (x, s(15)), self.fit(b["note"], self.font("r", 9.5), W - x - s(2)),
                      self.font("r", 9.5), FAINT)
        out.append((hdr, []))
        if not items:
            line = Image.new("RGBA", (W, s(22)), (0, 0, 0, 0))
            self.text(line, (0, s(14)), b.get("empty") or "", self.font("r", 10), FAINT)
            out.append((line, []))
            return out
        why_lines = 3 if level >= 6 else (2 if level >= 5 else (1 if level >= 2 else 0))
        n = len(items)
        gap = s(8)
        cw = int((W - gap * (n - 1)) / n)
        why_f = self.font("r", 9.5)
        chip_f = self.font("s", 9.5)
        P = s(44 if level >= 5 else 32)
        lines = [self.wrap(e.get("why", ""), why_f, cw - s(20), why_lines) if why_lines else []
                 for e in items]
        chip_h = s(18)
        ch = (s(10) + P + s(8) + chip_h
              + (max(len(l) for l in lines) * s(15) + s(6) if why_lines else s(4)))
        row = Image.new("RGBA", (W, ch), (0, 0, 0, 0))
        hits = []
        for i, e in enumerate(items):
            x0 = i * (cw + gap)
            edge = rgba(GOLD, 200) if e.get("hover") else rgba(GOOD, 110)
            self.rrect(row, (x0, 0, x0 + cw, ch), s(8), CARD, outline=edge, width=1)
            port = self.portrait(e.get("cid") or 0, P, rgba(GOOD, 230))
            row.alpha_composite(port, (x0 + s(10), s(10)))
            nb = s(18)
            self.rrect(row, (x0 + s(4), s(4), x0 + s(4) + nb, s(4) + nb), nb // 2, GOOD)
            self.text(row, (x0 + s(4) + nb / 2, s(4) + nb / 2), str(i + 1),
                      self.font("b", 9), BG, "mm")
            tx = x0 + s(10) + P + s(8)
            sf = self.font("b", 15)
            sc = e.get("score", "")
            sw = self.tw(sc, sf)
            self.text(row, (x0 + cw - s(10), s(10) + P // 2 + s(5)), sc, sf,
                      MOOD_COLOR.get(e.get("mood"), TEXT), "rs")
            nf = self.font("b", 11.5)
            ny = s(10) + P // 2 - s(1)
            self.text(row, (tx, ny), self.fit(e.get("name", ""), nf, x0 + cw - tx - sw - s(16)),
                      nf, GOLD)
            bar_w = x0 + cw - tx - sw - s(18)
            if bar_w > s(20):
                self.rrect(row, (tx, ny + s(6), tx + bar_w, ny + s(11)), s(2), PANEL)
                self.rrect(row, (tx, ny + s(6), tx + max(s(5), bar_w * e.get("frac", 0)), ny + s(11)),
                           s(2), GOOD)
            if e.get("hover"):
                self.text(row, (tx, s(10) + P - s(1)), "your hover", self.font("s", 8.5), GOLD)
            cy = s(10) + P + s(8)
            cx = x0 + s(10)
            for lab, val, mood in e.get("chips") or []:
                body = f"{lab} {val}"
                wpx = self.tw(body, chip_f) + s(12)
                if cx + wpx > x0 + cw - s(8):
                    break
                col = MOOD_COLOR.get(mood, MUTED)
                self.rrect(row, (cx, cy, cx + wpx, cy + chip_h), chip_h // 2, rgba(col, 40),
                           outline=rgba(col, 150))
                self.text(row, (cx + s(6), cy + chip_h - s(5)), body, chip_f, col)
                cx += wpx + s(5)
            ly = cy + chip_h + s(16)
            for ln in lines[i]:
                self.text(row, (x0 + s(10), ly), ln, why_f, MUTED)
                ly += s(15)
            cid = int(e.get("cid") or 0)
            tip = e.get("tip", "")
            if cid:
                tip = (tip + "\n\n" if tip else "") + f"Click to select {e.get('name', '')} in the client."
            # 7th element: what a click does — hover this champion in champ select
            hits.append((x0, 0, x0 + cw, ch, f"{e.get('name', '')}: {sc} overall",
                         tip, ("pick", cid) if cid else None))
        out.append((row, hits))
        return out

    def _text_block(self, W, text, color=FAINT, size=10, max_lines=4):
        f = self.font("r", size)
        lines = self.wrap(text, f, W - self.px(4), max_lines)
        im = Image.new("RGBA", (W, self.px(17) * len(lines) + self.px(6)), (0, 0, 0, 0))
        for i, ln in enumerate(lines):
            self.text(im, (0, self.px(14) + i * self.px(17)), ln, f, color)
        return im

    def _blocks(self, m, W, level):
        """The page at one detail level: [(height, gap after, draw(page, y))]."""
        s = self.px
        out = []

        def pic(im, gap):
            out.append((im.height, gap, lambda page, y, im=im: page.alpha_composite(im, (0, y))))

        if m.get("picks"):
            pl = self._picks_block(m["picks"], W, level)
            for i, (im, hits) in enumerate(pl):
                def draw(page, y, im=im, hits=hits):
                    page.alpha_composite(im, (0, y))
                    self.hits.extend((int(h[0]), int(h[1] + y), int(h[2]), int(h[3] + y)) + tuple(h[4:])
                                     for h in hits)
                out.append((im.height, s(12) if i == len(pl) - 1 else s(4), draw))
        if m.get("bans"):
            bl = self._bans_block(m["bans"], W, level)
            for i, im in enumerate(bl):
                pic(im, s(12) if i == len(bl) - 1 else s(4))
        if m.get("hint") and level >= 5:
            pic(self._text_block(W, m["hint"], FAINT, 9.5), s(8))

        mode = m.get("mode")
        gap = s(7) if level >= 5 else s(5)
        if mode == "teams":
            gut = s(48)
            cw = (W - gut) // 2
            hdr = Image.new("RGBA", (W, s(24)), (0, 0, 0, 0))
            for i, (title, col, key) in enumerate((("YOUR TEAM", ALLY, "ally"),
                                                   ("ENEMY TEAM", ENEMY, "enemy"))):
                x0 = 0 if i == 0 else cw + gut
                self.rrect(hdr, (x0, s(4), x0 + s(4), s(18)), s(2), col)
                tw = self.text(hdr, (x0 + s(11), s(16)), title, self.font("b", 11), col)
                sub = (m.get("teams") or {}).get(key)
                if sub:
                    self.text(hdr, (x0 + s(11) + tw + s(10), s(16)), sub, self.font("r", 10), MUTED)
            pic(hdr, s(3))
            for a, e, lane in m.get("rows") or []:
                h = max(self._card_layer(a, cw, level)[1] if a else 0,
                        self._card_layer(e, cw, level)[1] if e else 0)

                def draw(page, y, a=a, e=e, lane=lane, h=h):
                    if a:
                        page.alpha_composite(self.card(a, cw, level, h), (0, y))
                        self._place_hits(a, cw, level, 0, y)
                    if e:
                        page.alpha_composite(self.card(e, cw, level, h), (cw + gut, y))
                        self._place_hits(e, cw, level, cw + gut, y)
                    if lane:
                        I = s(26 if h >= s(90) else 20)
                        cx = cw + gut // 2
                        page.alpha_composite(self.lane_icon(lane, I, GOLD),
                                             (cx - I // 2, y + h // 2 - I // 2 - s(6)))
                        self.text(page, (cx, y + h // 2 + I // 2 + s(5)), LANE_LABEL.get(lane, ""),
                                  self.font("b", 7.5), MUTED, "ms")
                    else:
                        self.text(page, (cw + gut // 2, y + h // 2), "vs",
                                  self.font("s", 9), FAINT, "mm")
                out.append((h, gap, draw))
        elif mode == "list":
            for c in m.get("cards") or []:
                h = self._card_layer(c, W, level)[1]
                out.append((h, gap, lambda page, y, c=c: (
                    page.alpha_composite(self.card(c, W, level), (0, y)),
                    self._place_hits(c, W, level, 0, y))))
        else:
            pic(self._text_block(W, m.get("empty") or "Nobody to scout yet.", MUTED, 10.5), s(10))
            strip = Image.new("RGBA", (W, s(40)), (0, 0, 0, 0))
            for i, lane in enumerate(LANES):
                strip.alpha_composite(self.lane_icon(lane, s(24), FAINT), (i * s(36), s(8)))
            pic(strip, 0)
        return out

    def _place_hits(self, c, w, level, ox, oy):
        for x0, y0, x1, y1, title, why in self._card_layer(c, w, level)[3]:
            self.hits.append((int(x0 + ox), int(y0 + oy), int(x1 + ox), int(y1 + oy),
                              title, why))

    @staticmethod
    def _height(blocks):
        return sum(h + g for h, g, _d in blocks) - (blocks[-1][1] if blocks else 0)

    def fit_level(self, m, W, H):
        """The richest detail level whose page fits in H pixels (0 if none
        does). Starts from the last level used, so a repaint usually costs
        one or two layouts."""
        if H <= 0:
            return MAX_LEVEL
        fits = lambda lv: self._height(self._blocks(m, W, lv)) <= H
        lv = min(MAX_LEVEL, self._level)
        if fits(lv):
            while lv < MAX_LEVEL and fits(lv + 1):
                lv += 1
        else:
            while lv > 0 and not fits(lv):
                lv -= 1
        return lv

    def choose_zoom(self, m, W, H, base):
        """Set the zoom and detail level for a W×H page. A small window keeps
        the display's own scale and shows the most detail that fits. A big one
        zooms in as far as it can while at least ZOOM_FLOOR_LEVEL (or what fit
        unzoomed, if less) still fits and cards stay full width."""
        self.set_scale(base)
        lb = self.fit_level(m, W, H)
        self._level = lb
        min_w = ZOOM_MIN_WIDTH.get(m.get("mode"))
        if H <= 0 or not min_w:
            return
        floor_lv = min(ZOOM_FLOOR_LEVEL, lb)
        zmax = min(ZOOM_MAX * base, W / min_w)
        h_floor = self._height(self._blocks(m, W, floor_lv))
        z = min(zmax, base * H / max(1, h_floor))
        z = int(z / ZOOM_STEP) * ZOOM_STEP               # steps, so repaints reuse layouts
        while z > base + 1e-6:
            self.set_scale(z)
            if self._height(self._blocks(m, W, floor_lv)) <= H:
                self._level = floor_lv
                self._level = self.fit_level(m, W, H)    # more detail, if it fits too
                return
            z = round(z - ZOOM_STEP, 2)
        self.set_scale(base)
        self._level = lb

    def page(self, m):
        """The whole Scouting page as one RGB picture, at the zoom and detail
        level that fill the window (m['height']; 0 = no limit). Afterwards
        `self.hits` holds [(x0, y0, x1, y1, title, why)] for every tag pill,
        and `self.s` the zoom used."""
        base = max(0.75, min(3.0, float(m.get("scale") or 1.0)))
        self.set_scale(base)
        W = max(self.px(320), int(m.get("width") or 640))
        H = int(m.get("height") or 0)
        self.choose_zoom(m, W, H, base)
        s = self.px
        self.hits = []
        blocks = self._blocks(m, W, self._level)
        page = Image.new("RGBA", (W, max(self._height(blocks), H, s(40))), rgba(BG))
        y = 0
        for h, g, draw in blocks:
            draw(page, y)
            y += h + g
        return page.convert("RGB")
