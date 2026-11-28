"""Read a checksummed RGB strip; deliver data through existing LoD addon slots."""
import ctypes
from ctypes import wintypes
from pathlib import Path
import re

COLUMNS = 128
ROWS = 84
SLOT_COUNT = 2048


def _rgb_to_val(rgb):
    if any(48 < component < 207 for component in rgb):
        return None
    return (int(rgb[0] >= 128) << 2) | (int(rgb[1] >= 128) << 1) | int(rgb[2] >= 128)


def _measure_pitch_x(px, width, y=2):
    if width < 16 or y >= px.size[1] if hasattr(px, "size") else False:
        pass
    runs = []
    start = 0
    limit = min(600, width)
    for x in range(1, limit + 1):
        cur = None if x == limit else _rgb_to_val(px[x, y][:3])
        prev = _rgb_to_val(px[start, y][:3])
        if cur != prev:
            if prev is not None and (x - start) >= 2:
                runs.append(x - start)
            start = x
    if not runs:
        return None
    runs.sort()
    med = runs[len(runs) // 2]
    cluster = [r for r in runs if abs(r - med) <= 1]
    return sum(cluster) / len(cluster) if cluster else float(med)


def _measure_pitch_y(px, height, x=2):
    runs = []
    start = 0
    limit = min(400, height)
    for y in range(1, limit + 1):
        cur = None if y == limit else _rgb_to_val(px[x, y][:3])
        prev = _rgb_to_val(px[x, start][:3])
        if cur != prev:
            if prev is not None and (y - start) >= 2:
                runs.append(y - start)
            start = y
    if not runs:
        return None
    runs.sort()
    med = runs[len(runs) // 2]
    cluster = [r for r in runs if abs(r - med) <= 1]
    return sum(cluster) / len(cluster) if cluster else float(med)


def _parse_frame(result):
    a = b = 0
    for byte in result[2:-2]:
        a = (a + byte) % 255
        b = (b + a) % 255
    if result[-2:] != bytes((a, b)):
        return None
    try:
        fields = result[4:-2].decode("utf-8").split("\x1f", 8)
        context = ""
        if len(fields) in (8, 9):
            session, request_id, slot, owner, author, owners, guests, question = fields[:8]
            if len(fields) == 9 and author.casefold() == owner.casefold():
                context = fields[8]
            queue_info = {"owner": owner, "owner_queued": int(owners), "guest_queued": int(guests)}
        else:
            session, request_id, slot, author, question = fields
            queue_info = {"owner": author, "owner_queued": 0, "guest_queued": 0}
        if not re.fullmatch(r"\d+-\d+", session) or not request_id.isdigit():
            return None
        slot = int(slot)
        if not 1 <= slot <= SLOT_COUNT or not author or not question:
            return None
        return {
            "session": session,
            "id": request_id,
            "slot": slot,
            "author": author,
            "question": question,
            "character_context": context,
            **queue_info,
        }
    except (UnicodeError, ValueError):
        return None


def _decode_grid(px, width, height, cw, ch):
    if not cw or not ch or cw <= 0 or ch <= 0:
        return None
    raw = bytearray()
    acc = bits = 0
    expected_total = None

    for row in range(ROWS):
        sy = int((row + 0.5) * ch)
        if sy >= height:
            return None
        for col in range(COLUMNS):
            sx = int((col + 0.5) * cw)
            if sx >= width:
                return None
            r, g, b = px[sx, sy][:3]
            val = _rgb_to_val((r, g, b))
            if val is None:
                val = (int(r >= 128) << 2) | (int(g >= 128) << 1) | int(b >= 128)

            acc = (acc << 3) | val
            bits += 3
            while bits >= 8:
                bits -= 8
                raw.append((acc >> bits) & 255)
                acc &= (1 << bits) - 1

                if len(raw) == 2 and raw != b"\xc7\x1a":
                    return None
                if len(raw) == 4:
                    plen = int.from_bytes(raw[2:4], "big")
                    if not 8 <= plen <= 4000:
                        return None
                    expected_total = plen + 6
                if expected_total is not None and len(raw) >= expected_total:
                    return _parse_frame(bytes(raw[:expected_total]))
    return None


def decode(image, cell=4.0):
    """Return session/id/slot/author/question; reject incomplete or corrupted frames."""
    px = image.load()
    cw = _measure_pitch_x(px, image.width, y=2)
    ch = _measure_pitch_y(px, image.height, x=2)
    if cw and ch:
        parsed = _decode_grid(px, image.width, image.height, cw, ch)
        if parsed is not None:
            return parsed
    return _decode_grid(px, image.width, image.height, float(cell), float(cell))


def lua_string(text):
    return '"' + "".join("\\%03d" % byte for byte in text.encode("utf-8")) + '"'


def settings_lua(settings):
    return (
        "WoWLLMChatSettings={share_replies=%s,allow_others=%s,guest_cooldown_seconds=%d,max_guest_queue=%d,share_character_context=%s,include_gold=%s,include_gearscore=%s,character_replies_private=%s}\n"
        % (
            "true" if settings.get("share_replies", True) else "false",
            "true" if settings.get("allow_others", True) else "false",
            int(settings.get("guest_cooldown_seconds", 300)),
            int(settings.get("max_guest_queue", 20)),
            "true" if settings.get("share_character_context", True) else "false",
            "true" if settings.get("include_gold", False) else "false",
            "true" if settings.get("include_gearscore", False) else "false",
            "true" if settings.get("character_replies_private", True) else "false",
        )
    )


def publish_settings(addons, settings):
    content = settings_lua(settings) + "WoWLLMChatReply=nil\n"
    for slot in range(1, SLOT_COUNT + 1):
        path = Path(addons) / ("WoWLLMChat_S%04d" % slot) / "Reply.lua"
        if not path.is_file():
            raise FileNotFoundError("Reply addons are missing. Run Setup before starting the bridge.")
        temporary = path.with_suffix(".tmp")
        temporary.write_text(content, encoding="ascii")
        temporary.replace(path)


def publish(addons, request, answer, error=False, settings=None, private=False):
    content = "WoWLLMChatReply={session=%s,id=%s,text=%s,error=%s,private=%s}\n" % (
        lua_string(request["session"]),
        lua_string(request["id"]),
        lua_string(answer),
        "true" if error else "false",
        "true" if private else "false",
    )
    if settings is not None:
        content = settings_lua(settings) + content
    for slot in range(request["slot"], min(request["slot"] + 3, SLOT_COUNT + 1)):
        path = Path(addons) / ("WoWLLMChat_S%04d" % slot) / "Reply.lua"
        if not path.is_file():
            raise FileNotFoundError("Reply files are missing. Close the game and run Install.ps1: " + str(path))
        temporary = path.with_suffix(".tmp")
        temporary.write_text(content, encoding="ascii")
        temporary.replace(path)


class Capture:
    """Capture only a small corner of the foreground, configured game window."""

    def __init__(self, titles):
        if not hasattr(ctypes, "windll"):
            raise RuntimeError("Screen capture requires Windows.")
        self.user32 = ctypes.windll.user32
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        self.user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        try:
            set_context = self.user32.SetThreadDpiAwarenessContext
            set_context.argtypes = [ctypes.c_void_p]
            set_context.restype = ctypes.c_void_p
            set_context(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            pass
        self.titles = [title.casefold() for title in titles]
        self.cell = 4.0

    def read(self):
        from PIL import ImageGrab

        hwnd = self.user32.GetForegroundWindow()
        title = ctypes.create_unicode_buffer(512)
        self.user32.GetWindowTextW(hwnd, title, 512)
        if not any(candidate in title.value.casefold() for candidate in self.titles):
            return None
        rect, origin = wintypes.RECT(), wintypes.POINT(0, 0)
        if not self.user32.GetClientRect(hwnd, ctypes.byref(rect)) or not self.user32.ClientToScreen(
            hwnd, ctypes.byref(origin)
        ):
            return None
        if rect.right < 300 or rect.bottom < 200:
            return None
        image = ImageGrab.grab(
            bbox=(
                origin.x,
                origin.y,
                origin.x + min(1536, rect.right),
                origin.y + min(900, rect.bottom),
            ),
            all_screens=True,
        )
        return decode(image, self.cell)