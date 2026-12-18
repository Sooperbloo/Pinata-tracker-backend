import colorsys
import io
import os

from PIL import Image, ImageDraw, ImageFont

NATIVE_W, NATIVE_H = 174, 140
BAR_X0, BAR_W, BAR_H = 12, 154, 9
TEXT_X = 12
TITLE_Y = 9
ROW_TEXT_Y = (30, 63, 96)
ROW_BAR_Y = (51, 84, 117)
ROW_PITCH = 33

BG_TOP, BG_BOTTOM = (37, 27, 43), (21, 14, 21)
BORDER = (255, 255, 255)
TRACK = (43, 45, 49)
TEXT = (255, 255, 255)
STALE_TEXT = (150, 150, 150)

GREEN, YELLOW, RED = (87, 242, 135), (254, 231, 92), (237, 66, 69)
PARTY_PINK = (255, 85, 255)
MAINT_RED, MAINT_GREY = (255, 85, 85), (170, 170, 170)

YELLOW_FROM = 80
RED_FROM = 90

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = "/data" if os.path.isdir("/data") else SCRIPT_DIR
FONT_CANDIDATES = [
    os.environ.get("PINATA_FONT_PATH", ""),
    os.path.join(SCRIPT_DIR, "Silkscreen-Regular.ttf"),
    os.path.join(DATA_DIR, "Silkscreen-Regular.ttf"),
    os.path.join(SCRIPT_DIR, "Jersey10-Regular.ttf"),
    os.path.join(DATA_DIR, "Jersey10-Regular.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSansMono-Bold.ttf",
]
BOX_H = 14
TRACKING = float(os.environ.get("PINATA_TEXT_TRACKING", "0.5"))
FONT_SIZES = {
    "silkscreen": (10, 10, 6),
    "jersey": (20, 18, 10),
}
FALLBACK_SIZE = 14
FALLBACK_MIN_SIZE = 8

_font_path_cache = []


def _font_path():
    if not _font_path_cache:
        found = ""
        for path in FONT_CANDIDATES:
            if path and os.path.exists(path):
                try:
                    ImageFont.truetype(path, 10)
                except OSError:
                    continue
                found = path
                break
        _font_path_cache.append(found)
    return _font_path_cache[0]




def _load_font(size_px):
    path = _font_path()
    if path:
        return ImageFont.truetype(path, size_px)
    try:
        return ImageFont.load_default(size_px)
    except TypeError:
        return ImageFont.load_default()


def _sizes():
    name = os.path.basename(_font_path()).lower()
    for prefix, sizes in FONT_SIZES.items():
        if name.startswith(prefix):
            return sizes
    return FALLBACK_SIZE, FALLBACK_SIZE, FALLBACK_MIN_SIZE


def text_width(text, size, scale):
    if not text:
        return 0
    font = _load_font(size * scale)
    gap = round(TRACKING * scale)
    total = sum(font.getlength(ch) + gap for ch in text) - gap
    return total / scale


def fit_size(text, max_width, start, minimum, scale):
    size = start
    while size > minimum and text_width(text, size, scale) > max_width:
        size -= 1
    return size


def draw_segments(d, x, box_top, segments, size, scale):
    font = _load_font(size * scale)
    gap = round(TRACKING * scale)
    cap = -font.getbbox("H", anchor="ls")[1]
    baseline = round(box_top * scale + (BOX_H * scale + cap) / 2)
    cx = round(x * scale)
    for text, fill in segments:
        for ch in text:
            d.text((cx, baseline), ch, font=font, fill=fill, anchor="ls")
            cx += round(font.getlength(ch)) + gap


def bar_colour(count, max_count=100):
    percent = 100.0 * count / max(max_count, 1)
    if percent >= RED_FROM:
        return RED
    if percent >= YELLOW_FROM:
        return YELLOW
    return GREEN


def _rainbow(x, width):
    r, g, b = colorsys.hsv_to_rgb(x / max(width - 1, 1), 1.0, 1.0)
    return (round(r * 255), round(g * 255), round(b * 255))


def render_pinata_image(realms, scale=4, maintenance=False, title="Pinata Tracker"):
    row_count = 2 if maintenance else max(1, min(len(realms), 3))
    native_h = NATIVE_H - (3 - row_count) * ROW_PITCH
    img = Image.new("RGB", (NATIVE_W, native_h), BG_TOP)
    d = ImageDraw.Draw(img)

    for y in range(native_h):
        t = y / (native_h - 1)
        c = tuple(round(a + (b - a) * t) for a, b in zip(BG_TOP, BG_BOTTOM))
        d.line([(0, y), (NATIVE_W - 1, y)], fill=c)

    d.rectangle([3, 3, 170, native_h - 3], outline=BORDER, width=2)

    title_start, label_start, minimum = _sizes()
    texts = []

    title_size = fit_size(title, BAR_W, title_start, minimum, scale)
    texts.append((TEXT_X, TITLE_Y, [(title, TEXT)], title_size))

    if maintenance:
        texts.append((TEXT_X, 33, [("Under Maintenance", MAINT_RED)], title_size))
        texts.append((TEXT_X, 57, [("Check back soon", MAINT_GREY)], title_size))
        realms = []

    label_size = label_start
    for row in realms[:3]:
        if len(row) > 3 and row[3]:
            continue
        max_count = row[4] if len(row) > 4 else 100
        text = f"{row[0]}: {row[1] if isinstance(row[1], int) else '?'}/{max_count}"
        label_size = min(label_size, fit_size(text, BAR_W, label_start, minimum, scale))

    for i, row in enumerate(realms[:3]):
        name, count, stale = row[0], row[1], row[2]
        party = bool(row[3]) if len(row) > 3 else False
        max_count = row[4] if len(row) > 4 else 100
        ty, by = ROW_TEXT_Y[i], ROW_BAR_Y[i]
        if party:
            prefix, msg = f"{name}: ", "Pi\u00f1ata"
            size = fit_size(prefix + msg, BAR_W, label_start, minimum, scale)
            texts.append((TEXT_X, ty, [(prefix, TEXT), (msg, PARTY_PINK)], size))
            for x in range(BAR_W):
                d.line([(BAR_X0 + x, by), (BAR_X0 + x, by + BAR_H - 1)], fill=_rainbow(x, BAR_W))
            continue
        known = isinstance(count, int)
        label = f"{name}: {count}/{max_count}" if known else f"{name}: ?/{max_count}"
        texts.append((TEXT_X, ty, [(label, STALE_TEXT if (stale or not known) else TEXT)], label_size))
        d.rectangle([BAR_X0, by, BAR_X0 + BAR_W - 1, by + BAR_H - 1], fill=TRACK)
        if known and count > 0:
            fill_w = max(1, round(BAR_W * min(count, max_count) / max_count))
            colour = bar_colour(count, max_count)
            if stale:
                colour = tuple((c + 90) // 2 for c in colour)
            d.rectangle([BAR_X0, by, BAR_X0 + fill_w - 1, by + BAR_H - 1], fill=colour)

    if scale != 1:
        img = img.resize((NATIVE_W * scale, native_h * scale), Image.NEAREST)
    td = ImageDraw.Draw(img)
    for x, box_top, segments, size in texts:
        draw_segments(td, x, box_top, segments, size, scale)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
