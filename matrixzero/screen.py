"""320x170 framebuffer. Rows are 640 bytes of RGB565."""

from __future__ import annotations

import os

from PIL import Image, ImageDraw, ImageFont

W, H = 320, 170

BG = (16, 20, 24)
BAR = (22, 28, 34)
FG = (232, 238, 242)
DIM = (139, 151, 163)
ACCENT = (61, 220, 151)
SELECT = (30, 58, 50)
WARN = (230, 180, 80)
DANGER = (255, 107, 107)
BLUE = (126, 182, 255)
LINE = (42, 52, 62)
FIELD = (12, 16, 20)


def load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    names = (
        ["DejaVuSans-Bold.ttf", "DejaVuSans.ttf"] if bold else ["DejaVuSans.ttf"]
    )
    roots = [
        "/usr/share/fonts/truetype/dejavu",
        "/usr/share/fonts/TTF",
        "/usr/share/fonts/dejavu",
        "/usr/share/fonts/gnu-free",
        os.path.expanduser("~/.local/share/fonts"),
    ]
    extra = {
        "DejaVuSans.ttf": ["FreeSans.otf", "FiraSans-Regular.ttf", "AdwaitaSans-Regular.ttf"],
        "DejaVuSans-Bold.ttf": ["FreeSansBold.otf", "FiraSans-Bold.ttf"],
    }
    for root in roots:
        for name in names:
            path = os.path.join(root, name)
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
            for alt in extra.get(name, []):
                path = os.path.join(root, alt)
                if os.path.exists(path):
                    return ImageFont.truetype(path, size)
    return ImageFont.load_default()


class Screen:
    def __init__(self) -> None:
        self.path = os.environ.get("MATRIXZERO_FB", "")
        if not self.path:
            if os.path.exists("/dev/fb_lcd"):
                self.path = "/dev/fb_lcd"
            elif os.path.exists("/dev/fb0") and (
                os.environ.get("MATRIXZERO_FB_FORCE") == "1" or os.path.exists("/dev/input/cardputer-zero-internal")
            ):
                self.path = "/dev/fb0"
        self.fb = None
        if self.path:
            try:
                self.fb = open(self.path, "r+b", buffering=0)
            except OSError:
                self.fb = None
        self.font = load_font(15)
        self.font_b = load_font(15, bold=True)
        self.small = load_font(13)
        self._bright = ""
        self._woke = 0.0

    def canvas(self) -> Image.Image:
        return Image.new("RGB", (W, H), BG)

    def _sysfs(self, path: str, value: str | None = None) -> str:
        try:
            if value is None:
                with open(path, encoding="utf-8") as handle:
                    return handle.read().strip()
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(value)
            return value
        except OSError:
            return ""

    def asleep(self) -> bool:
        root = "/sys/class/backlight/backlight"
        bright = self._sysfs(root + "/brightness")
        if bright.isdigit() and int(bright) > 0:
            self._bright = bright
            return False
        power = self._sysfs(root + "/bl_power")
        blank = self._sysfs("/sys/class/graphics/fb0/blank")
        return bright == "0" or (power not in ("", "0")) or (blank not in ("", "0"))

    def wake(self) -> None:
        """Turn the panel back on after the launcher's idle sleep.

        The keypad is grabbed, so the launcher never sees the key that should
        wake the backlight, and the app looks frozen until it is restarted.
        """
        root = "/sys/class/backlight/backlight"
        if not self._bright:
            self._bright = "30"
        self._sysfs(root + "/brightness", self._bright)
        self._sysfs(root + "/bl_power", "0")
        self._sysfs("/sys/class/graphics/fb0/blank", "0")

    def reopen(self) -> None:
        if self.fb:
            try:
                self.fb.close()
            except OSError:
                pass
            self.fb = None
        if not self.path:
            return
        try:
            self.fb = open(self.path, "r+b", buffering=0)
        except OSError:
            self.fb = None

    def show(self, img: Image.Image) -> None:
        if self.fb is None:
            self.reopen()
        if self.fb is None:
            return
        import numpy as np

        rgb = np.asarray(img.convert("RGB"))
        r = (rgb[:, :, 0] >> 3).astype(np.uint16)
        g = (rgb[:, :, 1] >> 2).astype(np.uint16)
        b = (rgb[:, :, 2] >> 3).astype(np.uint16)
        packed = (r << 11) | (g << 5) | b
        raw = packed.astype("<u2").tobytes()
        try:
            self.fb.seek(0)
            self.fb.write(raw)
        except OSError:
            self.reopen()
            if self.fb is None:
                return
            try:
                self.fb.seek(0)
                self.fb.write(raw)
            except OSError:
                self.fb = None

    def close(self) -> None:
        if self.fb:
            self.fb.close()
            self.fb = None


_EMOJI_FONT = None
_EMOJI_GLYPHS: dict[tuple[str, int], Image.Image | None] = {}


def _emoji_font():
    global _EMOJI_FONT
    if _EMOJI_FONT is not None:
        return _EMOJI_FONT or None
    candidates = [
        os.path.expanduser("~/.local/share/matrixzero/NotoColorEmoji.ttf"),
        "/usr/share/fonts/noto/NotoColorEmoji.ttf",
        "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
        os.path.join(os.path.dirname(__file__), "fonts", "NotoColorEmoji.ttf"),
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                # The color bitmaps only exist at this size.
                _EMOJI_FONT = ImageFont.truetype(path, 109)
                return _EMOJI_FONT
            except OSError:
                continue
    _EMOJI_FONT = False
    return None


def emoji_glyph(char: str, size: int) -> Image.Image | None:
    key = (char, size)
    if key in _EMOJI_GLYPHS:
        return _EMOJI_GLYPHS[key]
    font = _emoji_font()
    glyph = None
    if font is not None:
        sheet = Image.new("RGBA", (160, 140), (0, 0, 0, 0))
        try:
            ImageDraw.Draw(sheet).text((0, 0), char, font=font, embedded_color=True)
        except Exception:
            sheet = None
        box = sheet.getbbox() if sheet is not None else None
        if box:
            glyph = sheet.crop(box)
            scale = size / max(glyph.width, glyph.height)
            glyph = glyph.resize(
                (max(1, round(glyph.width * scale)), max(1, round(glyph.height * scale))),
                Image.Resampling.LANCZOS,
            )
    if len(_EMOJI_GLYPHS) > 256:
        _EMOJI_GLYPHS.clear()
    _EMOJI_GLYPHS[key] = glyph
    return glyph


def _is_emoji(code: int) -> bool:
    return (
        0x1F000 <= code <= 0x1FAFF
        or 0x2600 <= code <= 0x27BF
        or 0x2B00 <= code <= 0x2BFF
        or 0x2300 <= code <= 0x23FF
        or code in (0x203C, 0x2049, 0x2122, 0x2139, 0x3030, 0x303D, 0x3297, 0x3299, 0x00A9, 0x00AE)
    )


def _joins(code: int) -> bool:
    return code in (0xFE0F, 0x20E3) or 0x1F3FB <= code <= 0x1F3FF or 0xE0020 <= code <= 0xE007F


def split_emoji(text: str) -> list[tuple[bool, str]]:
    """Split text into (is_emoji, part) runs. Emoji runs are one cluster each."""
    if all(ord(ch) < 0x2190 for ch in text):
        return [(False, text)] if text else []
    parts: list[tuple[bool, str]] = []
    plain = ""
    i = 0
    while i < len(text):
        code = ord(text[i])
        if not _is_emoji(code):
            if code != 0xFE0F:
                plain += text[i]
            i += 1
            continue
        if plain:
            parts.append((False, plain))
            plain = ""
        end = i + 1
        if 0x1F1E6 <= code <= 0x1F1FF and end < len(text) and 0x1F1E6 <= ord(text[end]) <= 0x1F1FF:
            end += 1
        while end < len(text):
            nxt = ord(text[end])
            if _joins(nxt):
                end += 1
            elif nxt == 0x200D and end + 1 < len(text):
                end += 2
            else:
                break
        parts.append((True, text[i:end]))
        i = end
    if plain:
        parts.append((False, plain))
    return parts


def _font_size(font) -> int:
    return int(getattr(font, "size", 13) or 13)


def _plain_width(draw, text: str, font) -> int:
    if not text:
        return 0
    if hasattr(draw, "textlength"):
        return int(draw.textlength(text, font=font))
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0]


def text_width(draw: ImageDraw.ImageDraw, text: str, font) -> int:
    total = 0
    size = _font_size(font)
    for emoji, part in split_emoji(text):
        total += size + 1 if emoji else _plain_width(draw, part, font)
    return total


def draw_text(draw: ImageDraw.ImageDraw, xy, text: str, font=None, fill=None) -> None:
    """draw.text() that also paints color emoji."""
    parts = split_emoji(text)
    if len(parts) <= 1 and not (parts and parts[0][0]):
        draw.text(xy, text, font=font, fill=fill)
        return
    x, y = xy
    size = _font_size(font)
    for emoji, part in parts:
        if not emoji:
            draw.text((x, y), part, font=font, fill=fill)
            x += _plain_width(draw, part, font)
            continue
        glyph = emoji_glyph(part, size)
        if glyph is None:
            draw.text((x, y), part, font=font, fill=fill)
        else:
            draw._image.paste(glyph, (int(x), int(y) + 2 + (size - glyph.height) // 2), glyph)
        x += size + 1


def ellipsize(draw, text: str, font, width: int) -> str:
    text = text.replace("\n", " ")
    if text_width(draw, text, font) <= width:
        return text
    while text and text_width(draw, text + "…", font) > width:
        text = text[:-1]
    return text + "…"


def wrap(draw, text: str, font, width: int) -> list[str]:
    words = text.replace("\n", " \n ").split(" ")
    lines: list[str] = []
    cur = ""
    for word in words:
        if word == "\n":
            lines.append(cur)
            cur = ""
            continue
        trial = word if not cur else cur + " " + word
        if text_width(draw, trial, font) <= width:
            cur = trial
            continue
        if cur:
            lines.append(cur)
        if text_width(draw, word, font) <= width:
            cur = word
            continue
        chunk = ""
        for ch in word:
            if text_width(draw, chunk + ch, font) <= width:
                chunk += ch
            else:
                if chunk:
                    lines.append(chunk)
                chunk = ch
        cur = chunk
    if cur or not lines:
        lines.append(cur)
    return lines


def fit_cursor(draw, text: str, index: int, font, width: int) -> tuple[str, int]:
    """Slice ``text`` so the cursor at ``index`` stays inside ``width``."""
    start = 0
    while start < index and text_width(draw, text[start : index + 1], font) > width:
        start += 1
    shown = text[start:]
    while shown and text_width(draw, shown, font) > width:
        shown = shown[:-1]
    caret = text_width(draw, text[start:index], font)
    return shown, caret
