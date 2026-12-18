import colorsys
import io
import os

from PIL import Image, ImageDraw, ImageFont

NATIVE_W, NATIVE_H = 174, 140
BAR_X0, BAR_W, BAR_H = 12, 150, 9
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

FONT_CANDIDATES = [
    os.environ.get("PINATA_FONT_PATH", ""),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "minecraft.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSansMono-Bold.ttf",
]
FONT_SIZE = 14


def _load_font(size=FONT_SIZE):
    for path in FONT_CANDIDATES:
        if path and os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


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

    font = _load_font()
    d.text((TEXT_X, TITLE_Y), title, font=font, fill=TEXT)

    if maintenance:
        d.text((TEXT_X, 33), "Under Maintenance", font=font, fill=MAINT_RED)
        d.text((TEXT_X, 57), "Check back soon", font=font, fill=MAINT_GREY)
        realms = []

    label_size = FONT_SIZE
    for row in realms[:3]:
        if len(row) > 3 and row[3]:
            continue
        max_count = row[4] if len(row) > 4 else 100
        text = f"{row[0]}: {row[1] if isinstance(row[1], int) else '?'}/{max_count}"
        while label_size > 8 and d.textlength(text, font=_load_font(label_size)) > BAR_W:
            label_size -= 1
    label_font = _load_font(label_size)

    for i, row in enumerate(realms[:3]):
        name, count, stale = row[0], row[1], row[2]
        party = bool(row[3]) if len(row) > 3 else False
        max_count = row[4] if len(row) > 4 else 100
        ty, by = ROW_TEXT_Y[i], ROW_BAR_Y[i]
        if party:
            prefix, msg = f"{name}: ", "Piñata"
            pf, size = font, FONT_SIZE
            while size > 8 and d.textlength(prefix + msg, font=pf) > BAR_W:
                size -= 1
                pf = _load_font(size)
            ty_adj = ty + (FONT_SIZE - size) // 2
            d.text((TEXT_X, ty_adj), prefix, font=pf, fill=TEXT)
            d.text((TEXT_X + d.textlength(prefix, font=pf), ty_adj), msg, font=pf, fill=PARTY_PINK)
            for x in range(BAR_W):
                d.line([(BAR_X0 + x, by), (BAR_X0 + x, by + BAR_H - 1)], fill=_rainbow(x, BAR_W))
            continue
        known = isinstance(count, int)
        label = f"{name}: {count}/{max_count}" if known else f"{name}: ?/{max_count}"
        d.text((TEXT_X, ty + (FONT_SIZE - label_size) // 2), label, font=label_font, fill=STALE_TEXT if (stale or not known) else TEXT)
        d.rectangle([BAR_X0, by, BAR_X0 + BAR_W - 1, by + BAR_H - 1], fill=TRACK)
        if known and count > 0:
            fill_w = max(1, round(BAR_W * min(count, max_count) / max_count))
            colour = bar_colour(count, max_count)
            if stale:
                colour = tuple((c + 90) // 2 for c in colour)
            d.rectangle([BAR_X0, by, BAR_X0 + fill_w - 1, by + BAR_H - 1], fill=colour)

    if scale != 1:
        img = img.resize((NATIVE_W * scale, native_h * scale), Image.NEAREST)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
