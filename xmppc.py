#!/usr/bin/env python3
"""
xmppc - a proof-of-concept, irssi-flavoured terminal XMPP client.

Plaintext only (no TLS): intended for talking to local servers.

Features
  * irssi-like layout: topic bar, scrollback, status bar, input line, windows
  * timestamps on every line (server timestamps for history / delayed messages)
  * nick list for group chats (right-hand pane)
  * copy mode (F2 or /copy): the current window's text is dumped raw to the
    terminal with nothing else on screen and no updates, so multi-line messages
    can be selected with the mouse
  * paste mode (F3 or /paste): Enter inserts a newline instead of sending;
    send with Ctrl-S (or Alt-Enter). Bracketed paste is also honoured outside
    paste mode: pasted newlines never send.
  * bell / screen flash only when your nick is mentioned

Run `xmppc.py --help` for options, and type /help once inside.
"""

from __future__ import annotations

import argparse
import asyncio
import codecs
import curses
import datetime as dt
import getpass
import logging
import os
import re
import signal
import sys
import termios
import time
import unicodedata
import zlib
from dataclasses import dataclass

# Logging is off unless --debug-log is given (re-enabled in main()). Disable
# it before importing slixmpp, which logs a warning at import time.
logging.disable(logging.CRITICAL)

try:
    import slixmpp
    from slixmpp import JID
    from slixmpp.jid import InvalidJID
    from slixmpp.xmlstream.handler import Callback
    from slixmpp.xmlstream.matcher import MatchXPath
except ImportError:  # pragma: no cover
    sys.exit("xmppc needs slixmpp: pip install slixmpp (or apt install python3-slixmpp)")

log = logging.getLogger("xmppc")

NS_DELAY = "{urn:xmpp:delay}delay"
MAX_LINES = 5000           # scrollback per window
ESC_TIMEOUT = 0.03         # seconds to wait for the rest of an escape sequence
META_TIMEOUT = 2.0         # Esc followed by a key within this time acts as Alt+key

# --------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------

_CTRL_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def sanitize(text: str) -> str:
    """Normalise newlines and neutralise control characters (no terminal
    escape injection from remote text, which matters in copy mode)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CTRL_RE.sub("�", text)


def char_width(ch: str) -> int:
    if ch == "\t":
        return 1
    o = ord(ch)
    if o < 32 or 0x7F <= o < 0xA0:
        return 0
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def str_width(s: str) -> int:
    return sum(char_width(c) for c in s)


def truncate(s: str, width: int) -> str:
    out, w = [], 0
    for ch in s:
        cw = char_width(ch)
        if w + cw > width:
            break
        out.append(ch)
        w += cw
    return "".join(out)


def wrap_text(text: str, first_w: int, rest_w: int) -> list[str]:
    """Word-wrap one line (no newlines) to display widths; the first row may
    have a different width than the following ones."""
    rows: list[str] = []
    cur: list[str] = []
    cur_w = 0
    limit = max(1, first_w)
    for ch in text:
        cw = char_width(ch)
        if cur_w + cw > limit and cur:
            if ch == " ":
                rows.append("".join(cur))
                cur, cur_w, limit = [], 0, max(1, rest_w)
                continue
            brk = -1
            for i in range(len(cur) - 1, 0, -1):
                if cur[i] == " ":
                    brk = i
                    break
            if brk > 0:
                rows.append("".join(cur[:brk]))
                cur = cur[brk + 1:]
            else:
                rows.append("".join(cur))
                cur = []
            cur_w = sum(char_width(c) for c in cur)
            limit = max(1, rest_w)
            if cur_w + cw > limit:
                rows.append("".join(cur))
                cur, cur_w = [], 0
        cur.append(ch)
        cur_w += cw
    rows.append("".join(cur))
    return rows


def now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def mentions(text: str, nick: str) -> bool:
    if not nick:
        return False
    return re.search(r"(?<!\w)" + re.escape(nick) + r"(?!\w)", text, re.I) is not None


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class Line:
    ts: dt.datetime
    kind: str            # msg | action | info | error | day
    text: str
    nick: str = ""
    own: bool = False
    hilight: bool = False
    delayed: bool = False


@dataclass
class Occupant:
    nick: str
    jid: str = ""
    role: str = ""
    affiliation: str = ""
    show: str = ""
    status: str = ""

    @property
    def away(self) -> bool:
        return self.show in ("away", "xa", "dnd")

    @property
    def prefix(self) -> str:
        if self.role == "moderator":
            return "@"
        if self.role == "visitor":
            return "-"
        return " "

    @property
    def rank(self) -> int:
        return {"moderator": 0, "participant": 1, "visitor": 2}.get(self.role, 3)


class Window:
    def __init__(self, kind: str, key: str, name: str):
        self.kind = kind          # status | room | query
        self.key = key            # room bare JID, peer JID, or "" for status
        self.name = name
        self.lines: list[Line] = []
        self.activity = 0         # 0 none, 1 events, 2 messages, 3 hilight
        self.scroll = 0           # rows scrolled up from the bottom
        self.view_bottom = -1     # index of the line shown on the bottom row
        self.topic = ""
        # group chat state
        self.occupants: dict[str, Occupant] = {}
        self.my_nick = ""
        self.joined = False
        self.want_join = False
        self.topic_seen = False
        self.join_attempts = 0
        self.password: str | None = None
        self.last_spoke: dict[str, float] = {}
        # private chat state: monotonic time of the last message either way
        self.last_activity: float | None = None


# --------------------------------------------------------------------------
# Keyboard input: our own escape-sequence parser (curses' getch is not used),
# which gives us bracketed paste and works while curses is suspended.
# --------------------------------------------------------------------------

_CSI_RE = re.compile(r"\x1b\[(\[[A-E]|[0-9;:<=>?]*[ -/]*[@-~])")
_CSI_PARTIAL_RE = re.compile(r"\x1b\[(\[|[0-9;:<=>?]*[ -/]*)$")
_TILDE_KEYS = {
    1: "HOME", 7: "HOME", 4: "END", 8: "END", 2: "INS", 3: "DEL",
    5: "PGUP", 6: "PGDN", 11: "F1", 12: "F2", 13: "F3", 14: "F4", 15: "F5",
    17: "F6", 18: "F7", 19: "F8", 20: "F9", 21: "F10", 23: "F11", 24: "F12",
}
_LETTER_KEYS = {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT",
                "H": "HOME", "F": "END", "Z": "S-TAB",
                "P": "F1", "Q": "F2", "R": "F3", "S": "F4", "M": "ENTER"}
_LINUX_F = {"[A": "F1", "[B": "F2", "[C": "F3", "[D": "F4", "[E": "F5"}
PASTE_START, PASTE_END = "\x1b[200~", "\x1b[201~"


def _ctrl_name(ch: str) -> str:
    if ch in ("\r", "\n"):
        return "ENTER"
    if ch in ("\x7f", "\x08"):
        return "BACKSPACE"
    if ch == "\t":
        return "TAB"
    if ch == "\x1b":
        return "ESC"
    if ch == "\x00":
        return "C-SPACE"
    return "C-" + chr(ord(ch) + 96)


class KeyParser:
    def __init__(self, on_key, on_text, on_paste):
        self.on_key, self.on_text, self.on_paste = on_key, on_text, on_paste
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.buf = ""
        self.in_paste = False
        self.paste_parts: list[str] = []

    def feed(self, data: bytes) -> bool:
        """Returns True if an incomplete escape sequence is pending."""
        self.buf += self.decoder.decode(data)
        return self._parse()

    def flush_escape(self):
        """Called after ESC_TIMEOUT: a lone/partial ESC is a real Escape key."""
        if self.buf.startswith("\x1b") and not self.in_paste:
            self.buf = self.buf[1:]
            self.on_key("ESC")
            self._parse()

    def _parse(self) -> bool:
        while self.buf:
            if self.in_paste:
                end = self.buf.find(PASTE_END)
                if end < 0:
                    keep = 0
                    for k in range(min(len(PASTE_END) - 1, len(self.buf)), 0, -1):
                        if PASTE_END.startswith(self.buf[-k:]):
                            keep = k
                            break
                    self.paste_parts.append(self.buf[:len(self.buf) - keep])
                    self.buf = self.buf[len(self.buf) - keep:]
                    return False
                self.paste_parts.append(self.buf[:end])
                self.buf = self.buf[end + len(PASTE_END):]
                self.in_paste = False
                text, self.paste_parts = "".join(self.paste_parts), []
                self.on_paste(text)
                continue

            ch = self.buf[0]
            if ch != "\x1b":
                if ord(ch) < 32 or ch == "\x7f":
                    self.buf = self.buf[1:]
                    self.on_key(_ctrl_name(ch))
                    continue
                # batch a run of printable characters
                i = 1
                while i < len(self.buf) and self.buf[i] != "\x1b" and \
                        ord(self.buf[i]) >= 32 and self.buf[i] != "\x7f":
                    i += 1
                text, self.buf = self.buf[:i], self.buf[i:]
                self.on_text(text)
                continue

            if len(self.buf) == 1:
                return True                      # lone ESC, wait a bit
            nxt = self.buf[1]
            if nxt == "[":
                m = _CSI_RE.match(self.buf)
                if not m:
                    if _CSI_PARTIAL_RE.match(self.buf):
                        return True              # incomplete sequence
                    self.buf = self.buf[2:]      # garbage, drop
                    continue
                self.buf = self.buf[m.end():]
                self._csi(m.group(1))
                continue
            if nxt == "O":
                if len(self.buf) < 3:
                    return True
                key = _LETTER_KEYS.get(self.buf[2])
                self.buf = self.buf[3:]
                if key:
                    self.on_key(key)
                continue
            if nxt == "\x1b":
                # ESC ESC [ D style alt-arrows: treat first ESC as Meta
                self.buf = self.buf[1:]
                m = _CSI_RE.match(self.buf)
                if m:
                    self.buf = self.buf[m.end():]
                    self._csi(m.group(1), meta=True)
                else:
                    self.on_key("ESC")
                continue
            # Alt + key
            self.buf = self.buf[2:]
            if ord(nxt) < 32 or nxt == "\x7f":
                self.on_key("M-" + _ctrl_name(nxt))
            else:
                self.on_key("M-" + nxt)
        return False

    def _csi(self, body: str, meta: bool = False):
        if body in _LINUX_F:
            self.on_key(_LINUX_F[body])
            return
        final, params = body[-1], body[:-1]
        if final == "~" and params == "200":
            self.in_paste = True
            return
        parts = [p for p in params.split(";") if p]
        mod = 1
        if len(parts) >= 2 and parts[1].isdigit():
            mod = int(parts[1])
        prefix = ""
        if meta or mod in (3, 4, 7, 8):
            prefix = "M-"
        if mod in (5, 6, 7, 8):
            prefix = "C-" + prefix
        if final == "~":
            if parts and parts[0].isdigit():
                key = _TILDE_KEYS.get(int(parts[0]))
                if key:
                    self.on_key(prefix + key)
            return
        key = _LETTER_KEYS.get(final)
        if key:
            self.on_key(prefix + key)
        # anything else (focus events, mouse, DA replies) is ignored


# --------------------------------------------------------------------------
# Input line editor
# --------------------------------------------------------------------------

class InputLine:
    def __init__(self):
        self.buf = ""
        self.pos = 0
        self.history: list[str] = []
        self.hidx: int | None = None
        self.draft = ""
        self.killed = ""

    def insert(self, s: str):
        self.buf = self.buf[:self.pos] + s + self.buf[self.pos:]
        self.pos += len(s)
        self.hidx = None

    def backspace(self):
        if self.pos > 0:
            self.buf = self.buf[:self.pos - 1] + self.buf[self.pos:]
            self.pos -= 1

    def delete(self):
        self.buf = self.buf[:self.pos] + self.buf[self.pos + 1:]

    def left(self):
        self.pos = max(0, self.pos - 1)

    def right(self):
        self.pos = min(len(self.buf), self.pos + 1)

    def _line_bounds(self):
        start = self.buf.rfind("\n", 0, self.pos) + 1
        end = self.buf.find("\n", self.pos)
        return start, (len(self.buf) if end < 0 else end)

    def home(self):
        self.pos = self._line_bounds()[0]

    def end(self):
        self.pos = self._line_bounds()[1]

    def word_left(self):
        p = self.pos
        while p > 0 and not self.buf[p - 1].isalnum():
            p -= 1
        while p > 0 and self.buf[p - 1].isalnum():
            p -= 1
        self.pos = p

    def word_right(self):
        p, n = self.pos, len(self.buf)
        while p < n and not self.buf[p].isalnum():
            p += 1
        while p < n and self.buf[p].isalnum():
            p += 1
        self.pos = p

    def kill_to_end(self):
        end = self._line_bounds()[1]
        if end == self.pos and end < len(self.buf):
            end += 1                      # at end of line: join with next
        self.killed = self.buf[self.pos:end]
        self.buf = self.buf[:self.pos] + self.buf[end:]

    def kill_to_start(self):
        start = self._line_bounds()[0]
        self.killed = self.buf[start:self.pos]
        self.buf = self.buf[:start] + self.buf[self.pos:]
        self.pos = start

    def kill_word(self):
        p = self.pos
        while p > 0 and self.buf[p - 1].isspace():
            p -= 1
        while p > 0 and not self.buf[p - 1].isspace():
            p -= 1
        self.killed = self.buf[p:self.pos]
        self.buf = self.buf[:p] + self.buf[self.pos:]
        self.pos = p

    def yank(self):
        if self.killed:
            self.insert(self.killed)

    def line_up(self) -> bool:
        start = self.buf.rfind("\n", 0, self.pos)
        if start < 0:
            return False
        col = self.pos - (start + 1)
        pstart = self.buf.rfind("\n", 0, start) + 1
        self.pos = min(pstart + col, start)
        return True

    def line_down(self) -> bool:
        nl = self.buf.find("\n", self.pos)
        if nl < 0:
            return False
        col = self.pos - (self.buf.rfind("\n", 0, self.pos) + 1)
        nend = self.buf.find("\n", nl + 1)
        if nend < 0:
            nend = len(self.buf)
        self.pos = min(nl + 1 + col, nend)
        return True

    def history_prev(self):
        if not self.history:
            return
        if self.hidx is None:
            self.draft = self.buf
            self.hidx = len(self.history)
        if self.hidx > 0:
            self.hidx -= 1
            self.buf = self.history[self.hidx]
            self.pos = len(self.buf)

    def history_next(self):
        if self.hidx is None:
            return
        self.hidx += 1
        if self.hidx >= len(self.history):
            self.hidx = None
            self.buf = self.draft
        else:
            self.buf = self.history[self.hidx]
        self.pos = len(self.buf)

    def take(self) -> str:
        text = self.buf
        if text.strip() and (not self.history or self.history[-1] != text):
            self.history.append(text)
            del self.history[:-500]
        self.buf, self.pos, self.hidx, self.draft = "", 0, None, ""
        return text


# --------------------------------------------------------------------------
# XMPP client (protocol side). All UI logic lives in App.
# --------------------------------------------------------------------------

class Client(slixmpp.ClientXMPP):
    def __init__(self, jid: JID, password: str):
        super().__init__(jid, password, plugin_config={
            # we deliberately run without TLS against local servers
            "feature_mechanisms": {"unencrypted_plain": True,
                                   "unencrypted_scram": True},
        })
        self.enable_starttls = False
        self.enable_direct_tls = False
        self.enable_plaintext = True
        self.register_plugin("xep_0030")   # service discovery (/list)
        self.register_plugin("xep_0045")   # multi-user chat
        self.register_plugin("xep_0199", {"keepalive": True, "interval": 120})
        # Detect servers that insist on TLS, which would otherwise stall silently.
        self.register_handler(Callback(
            "xmppc tls check",
            MatchXPath("{http://etherx.jabber.org/streams}features"),
            self._check_features))

    def _check_features(self, features):
        xml = features.xml
        tls = xml.find("{urn:ietf:params:xml:ns:xmpp-tls}starttls")
        mechs = xml.find("{urn:ietf:params:xml:ns:xmpp-sasl}mechanisms")
        if tls is not None and tls.find("{urn:ietf:params:xml:ns:xmpp-tls}required") is not None \
                and mechs is None and not self.authenticated:
            self.event("tls_required")


class UILogHandler(logging.Handler):
    """Send warnings/errors from slixmpp & co into the status window, since
    anything written to stderr would corrupt the curses screen."""

    def __init__(self, app: "App"):
        super().__init__(logging.WARNING)
        self.app = app

    def emit(self, record):
        try:
            msg = record.getMessage().splitlines()[0] if record.getMessage() else ""
            if record.exc_info and record.exc_info[1]:
                msg += f" ({record.exc_info[1]!r})"
            self.app.log_message(f"[{record.name}] {msg}")
        except Exception:
            pass


# --------------------------------------------------------------------------
# The application: windows, rendering, commands, XMPP event handling
# --------------------------------------------------------------------------

DEFAULT_SETTINGS = {
    "timestamp_format": "%H:%M:%S",
    "bell": "both",            # both | beep | flash | off
    "bell_on_private": True,   # also ring on private messages (not only mentions)
    "private_quiet": 10,       # private chats only ring after this many idle minutes (0 = always)
    "history": 20,             # history lines requested when joining a room
    "nicklist": True,
}
SETTING_CHOICES = {"bell": ("both", "beep", "flash", "off")}

HELP = """\
Commands:
  /join <room>[/nick] [password]  join a group chat (room, #room or room@service)
  /part [room] [reason]           leave a room (alias /leave)
  /nick <newnick>                 change your nick (in all rooms)
  /away [message]                 mark yourself away     /back  return
  /msg <nick|jid> <text>          send a private message
  /query <nick|jid>               open a private chat window
  /me <action>                    send an action
  /topic [text]                   show or set the room topic
  /names                          list room occupants   /whois <nick>
  /list [service]                 list rooms on the MUC service
  /win <n|next|prev|list>         switch window         /close  close window
  /clear                          clear window          /nicklist toggle nick list
  /copy                           copy mode (F2)        /paste  paste mode (F3)
  /set [name [value]]             show or change settings
  /reconnect                      reconnect to server   /quit [message]
  /say <text>  send text literally;  //text sends "/text"
Keys:
  Alt-1..9,0 or Esc then 1..9,0 / Ctrl-N / Ctrl-P / Alt-Left/Right  switch windows
  PgUp/PgDn scroll   Tab complete nick/command   Up/Down history
  Ctrl-A/E home/end  Ctrl-U/K/W kill  Ctrl-Y yank  Ctrl-C clear input  Ctrl-L redraw
  F2 copy mode   F3 paste mode (Enter = newline, Ctrl-S or Alt-Enter sends)"""


class App:
    def __init__(self, args, jid: JID, password: str):
        self.args = args
        self.jid = jid
        self.password = password
        self.server = args.server or jid.domain
        self.port = args.port
        self.nick = args.nick or jid.user or "xmppc"
        self.muc_service = args.muc or f"conference.{jid.domain}"
        self.settings = dict(DEFAULT_SETTINGS)

        self.status = Window("status", "", "(status)")
        self.windows: list[Window] = [self.status]
        self.current = self.status
        self.input = InputLine()
        self.comp: dict | None = None

        self.away = False
        self.away_msg = ""
        self.connected = False
        self.auth_failed = False
        self.quitting = False
        self.reconnecting = False
        self.sent_ids: set[str] = set()

        self.copy_mode = False
        self.copy_lines: list[str] = []
        self.copy_ends: list[int] = []
        self.copy_offset = 0
        self.copy_shown = 1
        self.copy_prefix = True
        self.copy_win: Window | None = None
        self.paste_mode = False

        self.scr = None
        self.attrs: dict[str, int] = {}
        self.nick_attrs: list[int] = []
        self.redraw_pending = False
        self.main_w = 80
        self.main_h = 20
        self.esc_timer = None
        self.meta_pending = 0.0    # time Escape was pressed (Esc acts as Meta)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.done: asyncio.Future | None = None
        self.xmpp: Client | None = None
        self.keys = KeyParser(self.on_key, self.on_text, self.on_paste)

    # ------------------------------------------------------------------ setup

    def attach_screen(self, scr):
        self.scr = scr
        self.init_colors()

    def init_colors(self):
        A = self.attrs
        colors = curses.has_colors()
        pairs: dict[tuple[int, int], int] = {}

        def c(fg, bg=-1):
            if not colors:
                return 0
            if (fg, bg) not in pairs:
                n = len(pairs) + 1
                try:
                    curses.init_pair(n, fg, bg)
                    pairs[(fg, bg)] = curses.color_pair(n)
                except curses.error:
                    pairs[(fg, bg)] = 0
            return pairs[(fg, bg)]

        B = curses.A_BOLD
        A["default"] = 0
        A["ts"] = 0
        A["dim"] = c(curses.COLOR_WHITE) | (0 if colors else 0)
        A["info"] = c(curses.COLOR_BLUE) | B
        A["error"] = c(curses.COLOR_RED) | B
        A["own"] = B
        A["hilight"] = c(curses.COLOR_YELLOW) | B
        A["hilight_nick"] = c(curses.COLOR_BLACK, curses.COLOR_YELLOW) | B
        A["action"] = c(curses.COLOR_MAGENTA) | B
        A["bar"] = c(curses.COLOR_WHITE, curses.COLOR_BLUE) if colors else curses.A_REVERSE
        A["bar_br"] = c(curses.COLOR_CYAN, curses.COLOR_BLUE) if colors else curses.A_REVERSE
        A["bar_b"] = A["bar"] | B
        A["bar_act1"] = A["bar"]
        A["bar_act2"] = A["bar"] | B
        A["bar_act3"] = (c(curses.COLOR_MAGENTA, curses.COLOR_BLUE) | B) if colors \
            else curses.A_REVERSE | B
        A["bar_warn"] = (c(curses.COLOR_YELLOW, curses.COLOR_BLUE) | B) if colors \
            else curses.A_REVERSE | B
        A["bar_err"] = (c(curses.COLOR_RED, curses.COLOR_BLUE) | B) if colors \
            else curses.A_REVERSE | B
        A["sep"] = c(curses.COLOR_BLUE)
        A["nl_op"] = c(curses.COLOR_GREEN) | B
        A["nl_away"] = c(curses.COLOR_BLUE)
        A["prompt"] = 0
        self.nick_attrs = [
            c(curses.COLOR_GREEN), c(curses.COLOR_CYAN), c(curses.COLOR_MAGENTA),
            c(curses.COLOR_YELLOW), c(curses.COLOR_RED), c(curses.COLOR_BLUE) | B,
            c(curses.COLOR_GREEN) | B, c(curses.COLOR_CYAN) | B,
            c(curses.COLOR_MAGENTA) | B, c(curses.COLOR_RED) | B,
        ]

    def nick_attr(self, nick: str) -> int:
        if not self.nick_attrs:
            return 0
        return self.nick_attrs[zlib.crc32(nick.encode()) % len(self.nick_attrs)]

    async def run(self):
        self.loop = asyncio.get_running_loop()
        self.done = self.loop.create_future()
        self.loop.set_exception_handler(
            lambda loop, ctx: self.log_message(f"[asyncio] {ctx.get('message')} "
                                               f"{ctx.get('exception', '')!r}"))
        os.set_blocking(0, False)
        self.loop.add_reader(0, self.on_stdin)
        self.loop.add_signal_handler(signal.SIGWINCH, self.on_resize)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            self.loop.add_signal_handler(sig, lambda: asyncio.ensure_future(self.quit()))

        self.print_info(self.status, f"xmppc - {self.jid} via {self.server}:{self.port} "
                                     f"(plaintext, no TLS). Type /help for help.")
        self.xmpp = Client(self.jid, self.password)
        x = self.xmpp
        x.add_event_handler("session_start", self.on_session_start)
        x.add_event_handler("disconnected", self.on_disconnected)
        x.add_event_handler("connection_failed", self.on_connection_failed)
        x.add_event_handler("failed_all_auth", self.on_failed_auth)
        x.add_event_handler("tls_required", self.on_tls_required)
        x.add_event_handler("stream_error", self.on_stream_error)
        x.add_event_handler("message", self.on_message)
        x.add_event_handler("message_error", self.on_message_error)
        x.add_event_handler("groupchat_message", self.on_groupchat_message)
        x.add_event_handler("groupchat_subject", self.on_groupchat_subject)
        x.add_event_handler("groupchat_presence", self.on_muc_presence)
        x.add_event_handler("presence_error", self.on_presence_error)

        for room in self.args.join:
            self.cmd_join(room, self.status)
        self.switch_to(self.status)
        self.connect()
        clock = asyncio.ensure_future(self.clock())
        self.draw()
        try:
            await self.done
        finally:
            clock.cancel()
            self.loop.remove_reader(0)

    async def clock(self):
        while True:
            t = now()
            await asyncio.sleep(60 - t.second + 0.05)
            self.schedule_redraw()

    def connect(self):
        self.print_info(self.status, f"Connecting to {self.server}:{self.port}...")
        self.xmpp.connect(self.server, self.port)

    # ------------------------------------------------------------ messages

    def add_line(self, win: Window, line: Line, level: int):
        if win.lines and line.kind != "day":
            last = win.lines[-1].ts.date()
            if line.ts.date() != last:
                day = Line(line.ts, "day", line.ts.strftime("Day changed to %d %b %Y"))
                win.lines.append(day)
                if win.scroll:
                    win.scroll += len(self.format_line(day, self.main_w))
        win.lines.append(line)
        if win.scroll:
            win.scroll += len(self.format_line(line, self.main_w))
        if len(win.lines) > MAX_LINES + 500:
            del win.lines[:len(win.lines) - MAX_LINES]
        if win is not self.current or self.copy_mode:
            win.activity = max(win.activity, level)
        self.schedule_redraw()

    def print_info(self, win: Window, text: str, level: int = 1, ts=None):
        self.add_line(win, Line(ts or now(), "info", sanitize(text)), level)

    def print_error(self, win: Window, text: str):
        self.add_line(win, Line(now(), "error", sanitize(text)), 1)

    def log_message(self, text: str):
        if self.status is not None:
            self.print_error(self.status, text)

    def notify(self):
        mode = self.settings["bell"]
        if mode == "off":
            return
        if self.copy_mode or self.scr is None:
            # curses is suspended: a plain BEL doesn't disturb the selection
            try:
                os.write(1, b"\a")
            except OSError:
                pass
            return
        try:
            if mode in ("beep", "both"):
                curses.beep()
            if mode in ("flash", "both"):
                curses.flash()
        except curses.error:
            pass

    # ------------------------------------------------------------- windows

    def find_window(self, key: str) -> Window | None:
        for w in self.windows:
            if w.key == key and w.kind != "status":
                return w
        return None

    def room_window(self, room: str) -> Window | None:
        w = self.find_window(room)
        return w if w and w.kind == "room" else None

    def room_name(self, room: JID) -> str:
        if room.domain == self.muc_service and room.user:
            return "#" + room.user
        return str(room.bare)

    def query_window(self, key: str, name: str, create: bool = True) -> Window | None:
        w = self.find_window(key)
        if w is None and create:
            w = Window("query", key, name)
            self.windows.append(w)
            self.print_info(w, f"Starting query with {key}")
        return w

    def switch_to(self, win: Window):
        self.current = win
        win.activity = 0
        self.comp = None
        self.schedule_redraw()

    def close_window(self, win: Window):
        if win is self.status:
            self.print_error(win, "Can't close the status window")
            return
        idx = self.windows.index(win)
        self.windows.remove(win)
        if self.current is win:
            self.switch_to(self.windows[max(0, idx - 1)])
        self.schedule_redraw()

    # ------------------------------------------------------------ rendering

    def schedule_redraw(self):
        if not self.redraw_pending and self.loop is not None:
            self.redraw_pending = True
            self.loop.call_soon(self.draw)

    def format_line(self, line: Line, width: int) -> list[list[tuple[str, int]]]:
        A = self.attrs
        segs: list[tuple[str, int]] = []
        body_attr = A.get("default", 0)
        if line.kind != "day":
            segs.append((line.ts.strftime(self.settings["timestamp_format"]) + " ",
                         A.get("ts", 0)))
        if line.kind == "msg":
            if line.own:
                nattr = A.get("own", 0)
            elif line.hilight:
                nattr = A.get("hilight_nick", 0)
            else:
                nattr = self.nick_attr(line.nick)
            segs += [("<", 0), (line.nick, nattr), ("> ", 0)]
            if line.hilight:
                body_attr = A.get("hilight", 0)
        elif line.kind == "action":
            nattr = A.get("hilight_nick", 0) if line.hilight else A.get("action", 0)
            segs += [(" * ", A.get("action", 0)), (line.nick, nattr), (" ", 0)]
            if line.hilight:
                body_attr = A.get("hilight", 0)
        elif line.kind == "error":
            segs.append(("-!- ", A.get("error", 0)))
            body_attr = A.get("error", 0)
        else:
            segs.append(("-!- ", A.get("info", 0)))
        pw = sum(str_width(t) for t, _ in segs)
        indent = pw if pw <= width // 2 else 0
        rows = []
        for n, sub in enumerate(line.text.split("\n")):
            sub = sub.expandtabs(4)
            fw = (width - pw) if n == 0 else (width - indent)
            for i, chunk in enumerate(wrap_text(sub, fw, width - indent)):
                if n == 0 and i == 0:
                    rows.append(segs + [(chunk, body_attr)])
                else:
                    rows.append([(" " * indent, 0), (chunk, body_attr)])
        return rows

    def render_window(self, win: Window, width: int, height: int):
        needed = height + win.scroll
        collected: list[tuple[int, list]] = []    # bottom-up
        exhausted = True
        for idx in range(len(win.lines) - 1, -1, -1):
            rows = self.format_line(win.lines[idx], width)
            for r in reversed(rows):
                collected.append((idx, r))
            if len(collected) >= needed:
                exhausted = False
                break
        if exhausted:
            win.scroll = max(0, min(win.scroll, len(collected) - height))
        view = collected[win.scroll:win.scroll + height]
        win.view_bottom = view[0][0] if view else -1
        view.reverse()
        return view

    def put(self, y: int, x: int, text: str, attr: int = 0):
        try:
            self.scr.addstr(y, x, text, attr)
        except curses.error:
            pass  # writing the bottom-right cell raises; harmless

    def put_segs(self, y: int, x: int, segs, maxw: int, fill: int | None = None):
        used = 0
        for text, attr in segs:
            if used >= maxw:
                break
            t = truncate(text.replace("\t", " "), maxw - used)
            if t:
                self.put(y, x + used, t, attr)
                used += str_width(t)
        if fill is not None and used < maxw:
            self.put(y, x + used, " " * (maxw - used), fill)

    def layout_input(self, W: int):
        prompt = f"[{self.current.name}] "
        if str_width(prompt) > W // 3:
            prompt = truncate(prompt, W // 3 - 2) + "] "
        pw = str_width(prompt)
        tw = max(4, W - pw - 1)
        rows: list[str] = []
        crow = ccol = 0
        idx = 0
        p = self.input.pos
        for ltext in self.input.buf.split("\n"):
            chunks, cur, cw, cstart = [], "", 0, idx
            for j, ch in enumerate(ltext):
                w = char_width(ch)
                if cw + w > tw:
                    chunks.append((cstart, cur))
                    cstart, cur, cw = idx + j, "", 0
                cur += ch
                cw += w
            chunks.append((cstart, cur))
            for k, (s, t) in enumerate(chunks):
                last = k == len(chunks) - 1
                if s <= p < s + len(t) or (last and p == s + len(t)):
                    crow, ccol = len(rows), str_width(t[:p - s])
                rows.append(t)
            idx += len(ltext) + 1
        return prompt, pw, rows, crow, ccol

    def draw(self):
        self.redraw_pending = False
        if self.copy_mode or self.scr is None:
            return
        scr = self.scr
        H, W = scr.getmaxyx()
        scr.erase()
        if H < 6 or W < 30:
            self.put(0, 0, "Terminal too small")
            scr.refresh()
            return
        A = self.attrs
        win = self.current

        prompt, pw, irows, crow, ccol = self.layout_input(W)
        max_in = max(1, min(8, (H - 4) // 3))
        top = 0
        if len(irows) > max_in:
            top = min(max(0, crow - max_in + 1), len(irows) - max_in)
        shown = irows[top:top + max_in]
        status_y = H - len(shown) - 1
        main_y, main_h = 1, status_y - 1

        # nick list geometry
        nl_w = 0
        occs: list[Occupant] = []
        if win.kind == "room" and self.settings["nicklist"] and W >= 60:
            occs = sorted(win.occupants.values(), key=lambda o: (o.rank, o.nick.casefold()))
            nl_w = min(max([str_width(o.nick) + 1 for o in occs] + [9]), 20, W // 4)
        main_w = W - (nl_w + 1 if nl_w else 0)
        self.main_w, self.main_h = main_w, main_h

        for i, (_, segs) in enumerate(self.render_window(win, main_w, main_h)):
            self.put_segs(main_y + i, 0, segs, main_w)

        if nl_w:
            sep_x = main_w
            for y in range(main_y, main_y + main_h):
                try:
                    scr.addch(y, sep_x, curses.ACS_VLINE, A["sep"])
                except curses.error:
                    pass
            visible = occs
            if len(occs) > main_h:
                visible = occs[:main_h - 1]
            for i, o in enumerate(visible):
                attr = A["nl_away"] if o.away else 0
                pattr = A["nl_op"] if o.prefix == "@" else attr
                self.put_segs(main_y + i, sep_x + 1,
                              [(o.prefix, pattr), (o.nick, attr)], nl_w)
            if len(occs) > main_h:
                self.put(main_y + main_h - 1, sep_x + 1,
                         truncate(f" +{len(occs) - len(visible)} more", nl_w), A["info"])

        # topic bar
        if win.kind == "room":
            state = "" if win.joined else " (not joined)"
            title = f" {win.name}{state}: {win.topic}" if win.topic else f" {win.name}{state}"
        elif win.kind == "query":
            title = f" Private chat with {win.key}"
        else:
            title = f" xmppc - {self.xmpp.boundjid if self.connected else self.jid}"
        self.put_segs(0, 0, [(title.replace("\n", " "), A["bar"])], W, fill=A["bar"])

        # status bar
        self.put_segs(status_y, 0, self.status_segments(), W, fill=A["bar"])

        # input
        for i, t in enumerate(shown):
            y = status_y + 1 + i
            if i == 0:
                self.put(y, 0, prompt, A["prompt"])
            self.put(y, pw, t.replace("\t", " "))
        try:
            curses.curs_set(1)
            scr.move(status_y + 1 + crow - top, min(W - 1, pw + ccol))
        except curses.error:
            pass
        scr.refresh()

    def status_segments(self):
        A = self.attrs
        bar, br, bb = A["bar"], A["bar_br"], A["bar_b"]
        win = self.current
        segs = [(" [", br), (now().strftime("%H:%M"), bar), ("] [", br)]
        nick = win.my_nick if win.kind == "room" and win.my_nick else self.nick
        segs.append((nick, bar))
        if self.away:
            segs.append(("(zZzZ)", bar))
        segs.append(("] [", br))
        segs.append((f"{self.windows.index(win) + 1}:", bar))
        segs.append((win.name, bb))
        if win.kind == "room" and win.joined:
            segs.append((f"({len(win.occupants)})", bar))
        segs.append(("]", br))
        act = [(i + 1, w.activity) for i, w in enumerate(self.windows)
               if w.activity and w is not win]
        if act:
            segs.append((" [", br))
            segs.append(("Act: ", bar))
            for n, (i, lvl) in enumerate(act):
                if n:
                    segs.append((",", bar))
                segs.append((str(i), A[f"bar_act{lvl}"]))
            segs.append(("]", br))
        if not self.connected:
            segs += [(" [", br), ("disconnected", A["bar_err"]), ("]", br)]
        if self.paste_mode:
            segs += [(" [", br), ("PASTE: Enter=newline ^S=send", A["bar_warn"]), ("]", br)]
        nlines = self.input.buf.count("\n")
        if nlines:
            segs += [(" [", br), (f"{nlines + 1} lines", A["bar_warn"]), ("]", br)]
        if win.scroll:
            segs += [(" [", br), ("-- more --", A["bar_warn"]), ("]", br)]
        return segs

    # -------------------------------------------------------------- copy mode

    def plain_lines(self, win: Window):
        """Raw text of a window for copy mode, with a map from Line index to
        the end of its plain lines (to keep the scroll position)."""
        out: list[str] = []
        ends: list[int] = []
        fmt = self.settings["timestamp_format"]
        for line in win.lines:
            if self.copy_prefix:
                ts = line.ts.strftime(fmt)
                if line.kind == "msg":
                    prefix = f"{ts} <{line.nick}> "
                elif line.kind == "action":
                    prefix = f"{ts}  * {line.nick} "
                elif line.kind == "day":
                    prefix = "-!- "
                else:
                    prefix = f"{ts} -!- "
                out.extend((prefix + line.text).split("\n"))
            elif line.kind in ("msg", "action"):
                out.extend(line.text.split("\n"))
            ends.append(len(out))
        return out, ends

    def enter_copy_mode(self):
        win = self.current
        self.copy_win = win
        self.copy_lines, self.copy_ends = self.plain_lines(win)
        # start at the position the window is currently scrolled to
        self.copy_offset = 0
        if win.scroll and 0 <= win.view_bottom < len(self.copy_ends):
            self.copy_offset = len(self.copy_lines) - self.copy_ends[win.view_bottom]
        self.copy_mode = True
        curses.endwin()
        try:
            attrs = termios.tcgetattr(0)
            attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG | termios.IEXTEN)
            attrs[0] &= ~(termios.IXON | termios.ICRNL)
            termios.tcsetattr(0, termios.TCSANOW, attrs)
        except termios.error:
            pass
        # endwin left the alternate screen; go back to it so that the user's
        # shell scrollback isn't polluted, and make sure autowrap is on.
        os.write(1, b"\x1b[?1049h\x1b[?7h\x1b[?25l")
        self.copy_render()

    def leave_copy_mode(self):
        self.copy_mode = False
        os.write(1, b"\x1b[?25h")
        try:
            cols, rows = os.get_terminal_size(1)
            curses.resizeterm(rows, cols)
        except (OSError, curses.error):
            pass
        self.scr.clearok(True)
        self.scr.refresh()          # restores curses' terminal modes
        self.current.activity = 0
        self.draw()

    def copy_render(self):
        try:
            cols, rows = os.get_terminal_size(1)
        except OSError:
            cols, rows = 80, 24
        lines = self.copy_lines
        avail = max(1, rows - 1)
        end = len(lines) - self.copy_offset
        pick: list[str] = []
        used = 0
        i = end - 1
        while i >= 0:
            h = max(1, -(-str_width(lines[i].expandtabs(8)) // cols))
            if used + h > avail:
                break
            pick.append(lines[i])
            used += h
            i -= 1
        if not pick and i >= 0:           # one enormous line: show its tail
            tail = lines[i][-(avail * cols):]
            pick, used = [tail], avail
        pick.reverse()
        self.copy_shown = max(1, len(pick))
        pos = f"{end}/{len(lines)}"
        header = (f" COPY MODE [{self.copy_win.name}] {pos} - select with the mouse | "
                  f"PgUp/PgDn/Up/Down scroll | t: timestamps+nicks "
                  f"{'on' if self.copy_prefix else 'off'} | q/Esc/F2: exit ")
        header = truncate(header, cols - 1)
        header += " " * (cols - 1 - str_width(header))
        out = "\x1b[H\x1b[2J\x1b[0m\x1b[7m" + header + "\x1b[0m\r\n"
        out += "\r\n" * (avail - used)
        out += "\r\n".join(pick)
        os.write(1, out.encode("utf-8", "replace"))

    def copy_key(self, key: str):
        n = len(self.copy_lines)
        if key in ("q", "Q", "ESC", "F2", "C-c", "C-q"):
            self.leave_copy_mode()
            return
        if key in ("t", "T"):
            self.copy_prefix = not self.copy_prefix
            self.copy_lines, self.copy_ends = self.plain_lines(self.copy_win)
            self.copy_offset = 0
        elif key == "PGUP" or key == "b":
            self.copy_offset += max(1, self.copy_shown - 1)
        elif key in ("PGDN", " ", "f"):
            self.copy_offset -= max(1, self.copy_shown - 1)
        elif key in ("UP", "k"):
            self.copy_offset += 1
        elif key in ("DOWN", "j", "ENTER"):
            self.copy_offset -= 1
        elif key in ("HOME", "g"):
            self.copy_offset = n
        elif key in ("END", "G"):
            self.copy_offset = 0
        else:
            return
        self.copy_offset = max(0, min(self.copy_offset, max(0, n - 1)))
        self.copy_render()

    # ------------------------------------------------------------- terminal

    def on_stdin(self):
        try:
            data = os.read(0, 65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            data = b""
        if not data:
            asyncio.ensure_future(self.quit())
            return
        if self.esc_timer:
            self.esc_timer.cancel()
            self.esc_timer = None
        if self.keys.feed(data):
            self.esc_timer = self.loop.call_later(ESC_TIMEOUT, self.keys.flush_escape)

    def on_resize(self):
        if self.copy_mode:
            self.copy_render()
            return
        try:
            cols, rows = os.get_terminal_size(1)
            curses.resizeterm(rows, cols)
        except (OSError, curses.error):
            pass
        self.scr.clear()
        self.draw()

    def on_text(self, text: str):
        if self.copy_mode:
            for ch in text:
                self.copy_key(ch)
            return
        if self.take_meta():
            self.on_key("M-" + text[0])
            text = text[1:]
            if not text:
                return
        self.comp = None
        self.input.insert(text)
        self.schedule_redraw()

    def take_meta(self) -> bool:
        """True if Escape was pressed just before (Esc+key == Alt+key)."""
        pending = self.meta_pending and self.loop.time() - self.meta_pending < META_TIMEOUT
        self.meta_pending = 0.0
        return bool(pending)

    def on_paste(self, text: str):
        if self.copy_mode:
            return
        self.comp = None
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = "".join(ch for ch in text if ch in "\n\t" or (ord(ch) >= 32 and ch != "\x7f"))
        self.input.insert(text)
        self.schedule_redraw()

    def on_key(self, key: str):
        if self.copy_mode:
            self.copy_key(key)
            return
        if key == "ESC":
            self.meta_pending = self.loop.time()
            return
        if self.take_meta() and not key.startswith("M-"):
            key = "M-" + key
        if key != "TAB":
            self.comp = None
        inp = self.input
        win = self.current
        if key == "ENTER":
            if self.paste_mode:
                inp.insert("\n")
            else:
                self.submit()
        elif key in ("C-s", "M-ENTER"):
            self.submit()
        elif key == "BACKSPACE":
            inp.backspace()
        elif key in ("DEL", "C-d"):
            inp.delete()
        elif key in ("LEFT", "C-b"):
            inp.left()
        elif key in ("RIGHT", "C-f"):
            inp.right()
        elif key in ("HOME", "C-a"):
            inp.home()
        elif key in ("END", "C-e"):
            inp.end()
        elif key in ("C-LEFT", "M-b"):
            inp.word_left()
        elif key in ("C-RIGHT", "M-f"):
            inp.word_right()
        elif key == "C-k":
            inp.kill_to_end()
        elif key == "C-u":
            inp.kill_to_start()
        elif key in ("C-w", "M-BACKSPACE"):
            inp.kill_word()
        elif key == "C-y":
            inp.yank()
        elif key == "C-c":
            inp.buf, inp.pos = "", 0
        elif key == "UP":
            if not inp.line_up():
                inp.history_prev()
        elif key == "DOWN":
            if not inp.line_down():
                inp.history_next()
        elif key == "TAB":
            self.complete()
        elif key == "PGUP":
            win.scroll += max(1, self.main_h - 2)
        elif key == "PGDN":
            win.scroll = max(0, win.scroll - max(1, self.main_h - 2))
            if win.scroll == 0:
                win.activity = 0
        elif key in ("C-HOME", "M-HOME"):
            win.scroll = 10 ** 9
        elif key in ("C-END", "M-END"):
            win.scroll = 0
        elif key in ("C-n", "M-RIGHT"):
            self.switch_to(self.windows[(self.windows.index(win) + 1) % len(self.windows)])
        elif key in ("C-p", "M-LEFT"):
            self.switch_to(self.windows[(self.windows.index(win) - 1) % len(self.windows)])
        elif key.startswith("M-") and len(key) == 3 and key[2] in "1234567890qwertyuio":
            n = "1234567890qwertyuio".index(key[2])
            if n < len(self.windows):
                self.switch_to(self.windows[n])
        elif key == "F2":
            self.enter_copy_mode()
            return
        elif key == "F3":
            self.toggle_paste()
        elif key == "F1":
            self.print_help(win)
        elif key == "C-l":
            self.scr.clear()
        self.schedule_redraw()

    def toggle_paste(self, value: bool | None = None):
        self.paste_mode = (not self.paste_mode) if value is None else value
        self.schedule_redraw()

    def complete(self):
        inp, win = self.input, self.current
        if self.comp is None:
            start = inp.pos
            while start > 0 and not inp.buf[start - 1].isspace():
                start -= 1
            prefix = inp.buf[start:inp.pos]
            if start == 0 and prefix.startswith("/"):
                cands = [f"/{c} " for c in sorted(COMMANDS)
                         if ("/" + c).startswith(prefix.lower())]
            else:
                nicks: list[str] = []
                if win.kind == "room":
                    others = [n for n in win.occupants if n != win.my_nick]
                    nicks = sorted(others, key=lambda n: (-win.last_spoke.get(n, 0),
                                                          n.casefold()))
                elif win.kind == "query":
                    nicks = [win.name]
                suffix = ": " if start == 0 else " "
                cands = [n + suffix for n in nicks
                         if n.casefold().startswith(prefix.casefold())]
            if not cands:
                return
            self.comp = {"start": start, "cands": cands, "idx": 0}
        else:
            self.comp["idx"] = (self.comp["idx"] + 1) % len(self.comp["cands"])
        start = self.comp["start"]
        cand = self.comp["cands"][self.comp["idx"]]
        inp.buf = inp.buf[:start] + cand + inp.buf[inp.pos:]
        inp.pos = start + len(cand)

    # ------------------------------------------------------------- commands

    def submit(self):
        text = self.input.take()
        win = self.current
        win.scroll = 0
        stripped = text.strip("\n")
        if not stripped.strip():
            return
        if stripped.startswith("/") and not stripped.startswith("//"):
            cmdline = stripped[1:]
            name, _, rest = cmdline.partition(" ")
            if "\n" in name:                 # "/foo\nbar": first line is the command
                name, _, more = name.partition("\n")
                rest = more + (" " + rest if rest else "")
            name = ALIASES.get(name.lower(), name.lower())
            func = COMMANDS.get(name)
            if func is None:
                self.print_error(win, f"Unknown command: /{name} (try /help)")
                return
            try:
                func(self, rest.strip(" "), win)
            except Exception as e:  # keep the UI alive on bugs
                log.exception("command failed")
                self.print_error(win, f"/{name} failed: {e!r}")
            return
        if stripped.startswith("//"):
            stripped = stripped[1:]
        self.send_text(win, stripped)

    def send_text(self, win: Window, text: str, action: bool = False):
        if not self.connected:
            self.print_error(win, "Not connected")
            return
        body = "/me " + text if action else text
        if win.kind == "room":
            if not win.joined:
                self.print_error(win, f"Not joined to {win.name}")
                return
            msg = self.xmpp.make_message(mto=win.key, mbody=body, mtype="groupchat")
            mid = self.xmpp.new_id()
            msg["id"] = mid
            self.sent_ids.add(mid)
            msg.send()
            self.add_line(win, Line(now(), "action" if action else "msg", sanitize(text),
                                    nick=win.my_nick, own=True), 0)
        elif win.kind == "query":
            msg = self.xmpp.make_message(mto=win.key, mbody=body, mtype="chat")
            msg["id"] = self.xmpp.new_id()
            msg.send()
            mynick = self.nick
            if "/" in win.key:   # MUC private message: use our room nick
                room = self.room_window(JID(win.key).bare)
                if room and room.my_nick:
                    mynick = room.my_nick
            self.add_line(win, Line(now(), "action" if action else "msg", sanitize(text),
                                    nick=mynick, own=True), 0)
            win.last_activity = time.monotonic()
        else:
            self.print_error(win, "This is the status window: /join a room or /msg someone")

    def print_help(self, win: Window):
        self.print_info(win, HELP, level=0)

    def resolve_room(self, name: str) -> JID | None:
        name = name.strip().lstrip("#")
        if not name:
            return None
        try:
            if "@" not in name:
                return JID(f"{name}@{self.muc_service}")
            return JID(JID(name).bare)
        except InvalidJID:
            return None

    def presence_kwargs(self) -> dict:
        if self.away:
            return {"pshow": "away", "pstatus": self.away_msg or None}
        return {}

    def send_join(self, win: Window, since: dt.datetime | None = None):
        pres = self.xmpp.make_presence(pto=JID(f"{win.key}/{win.my_nick}"),
                                       **self.presence_kwargs())
        pres.enable("muc_join")
        if win.password:
            pres["muc_join"]["password"] = win.password
        hist = pres["muc_join"]["history"]
        if since:
            since = since.astimezone(dt.timezone.utc) + dt.timedelta(seconds=1)
            hist["since"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            hist["maxstanzas"] = str(self.settings["history"])
        pres.send()

    def cmd_join(self, args: str, win: Window):
        parts = args.split()
        if not parts:
            self.print_error(win, "Usage: /join <room>[/nick] [password]")
            return
        target = parts[0]
        nick = None
        if "/" in target:
            target, _, nick = target.partition("/")
        room = self.resolve_room(target)
        if room is None:
            self.print_error(win, f"Invalid room name: {parts[0]}")
            return
        rw = self.room_window(str(room))
        if rw is None:
            rw = Window("room", str(room), self.room_name(room))
            self.windows.append(rw)
        if len(parts) > 1:
            rw.password = parts[1]
        if rw.joined and not nick:
            self.switch_to(rw)
            return
        rw.my_nick = nick or rw.my_nick or self.nick
        rw.want_join = True
        rw.join_attempts = 0
        self.switch_to(rw)
        if self.connected:
            rw.joined = False
            rw.occupants.clear()
            rw.topic_seen = False
            self.print_info(rw, f"Joining {room} as {rw.my_nick}...")
            self.send_join(rw)
        else:
            self.print_info(rw, f"Will join {room} as {rw.my_nick} once connected")

    def leave_room(self, rw: Window, reason: str = ""):
        rw.want_join = False
        if self.connected and rw.joined:
            self.xmpp.send_presence(pto=JID(f"{rw.key}/{rw.my_nick}"),
                                    ptype="unavailable", pstatus=reason or None)
        rw.joined = False

    def cmd_part(self, args: str, win: Window):
        target = win
        reason = args
        first = args.split(" ", 1)[0] if args else ""
        if first:
            room = self.resolve_room(first)
            rw = self.room_window(str(room)) if room else None
            if rw:
                target = rw
                reason = args[len(first):].strip()
        if target.kind != "room":
            self.print_error(win, "Not in a room (usage: /part [room] [reason])")
            return
        self.leave_room(target, reason)
        self.close_window(target)

    def cmd_close(self, args: str, win: Window):
        if win.kind == "room":
            self.leave_room(win, args)
        self.close_window(win)

    def cmd_nick(self, args: str, win: Window):
        new = args.strip()
        if not new or " " in new:
            self.print_error(win, "Usage: /nick <newnick>")
            return
        self.nick = new
        rooms = [w for w in self.windows if w.kind == "room"]
        changed = False
        for rw in rooms:
            if rw.joined and self.connected:
                self.xmpp.send_presence(pto=JID(f"{rw.key}/{new}"), **self.presence_kwargs())
                changed = True
            elif not rw.joined:
                rw.my_nick = new
        if not changed:
            self.print_info(win, f"Your nick is now {new}")

    def set_away(self, away: bool, msg: str = ""):
        self.away, self.away_msg = away, msg
        if self.connected:
            self.xmpp.send_presence(**self.presence_kwargs())
            for rw in self.windows:
                if rw.kind == "room" and rw.joined:
                    self.xmpp.send_presence(pto=JID(f"{rw.key}/{rw.my_nick}"),
                                            **self.presence_kwargs())
        text = ("You have been marked as being away" + (f": {msg}" if msg else "")
                if away else "You are no longer marked as being away")
        self.print_info(self.status, text)
        if self.current is not self.status:
            self.print_info(self.current, text)

    def cmd_away(self, args: str, win: Window):
        self.set_away(True, args.strip())

    def cmd_back(self, args: str, win: Window):
        if not self.away:
            self.print_error(win, "You are not away")
            return
        self.set_away(False)

    def resolve_target(self, target: str, win: Window) -> tuple[str, str] | None:
        """nick in current room -> MUC PM; otherwise a JID."""
        if win.kind == "room" and target in win.occupants:
            return f"{win.key}/{target}", target
        if "@" in target or "." in target:
            try:
                j = JID(target)
            except InvalidJID:
                return None
            if self.room_window(j.bare) and j.resource:
                return str(j), j.resource
            return j.bare, self.peer_name(j)
        if win.kind == "query":
            if target == win.name:
                return win.key, win.name
        try:
            j = JID(f"{target}@{self.jid.domain}")
        except InvalidJID:
            return None
        return j.bare, self.peer_name(j)

    def peer_name(self, j: JID) -> str:
        return j.user if j.domain == self.jid.domain and j.user else j.bare

    def cmd_msg(self, args: str, win: Window):
        target, _, text = args.partition(" ")
        if "\n" in target:
            target, _, more = target.partition("\n")
            text = more + text
        if not target or not text.strip():
            self.print_error(win, "Usage: /msg <nick|jid> <text>")
            return
        r = self.resolve_target(target, win)
        if r is None:
            self.print_error(win, f"Invalid target: {target}")
            return
        key, name = r
        qw = self.query_window(key, name)
        self.send_text(qw, text)

    def cmd_query(self, args: str, win: Window):
        target, _, text = args.partition(" ")
        if not target:
            self.print_error(win, "Usage: /query <nick|jid> [text]")
            return
        r = self.resolve_target(target, win)
        if r is None:
            self.print_error(win, f"Invalid target: {target}")
            return
        qw = self.query_window(*r)
        self.switch_to(qw)
        if text.strip():
            self.send_text(qw, text)

    def cmd_me(self, args: str, win: Window):
        if not args.strip():
            self.print_error(win, "Usage: /me <action>")
            return
        self.send_text(win, args, action=True)

    def cmd_say(self, args: str, win: Window):
        if args:
            self.send_text(win, args)

    def cmd_topic(self, args: str, win: Window):
        if win.kind != "room":
            self.print_error(win, "Not in a room")
            return
        if not args.strip():
            self.print_info(win, f"Topic for {win.name}: {win.topic}" if win.topic
                            else f"No topic set for {win.name}", level=0)
            return
        self.xmpp.plugin["xep_0045"].set_subject(win.key, args)

    def names_text(self, win: Window) -> str:
        occs = sorted(win.occupants.values(), key=lambda o: (o.rank, o.nick.casefold()))
        if not occs:
            return f"[Users {win.name}] (none)"
        cells = [f"[{o.prefix}{o.nick}]" for o in occs]
        cw = max(str_width(c) for c in cells) + 1
        per_row = max(1, (self.main_w - 13) // cw)
        rows = [f"[Users {win.name}]"]
        for i in range(0, len(cells), per_row):
            rows.append("".join(c + " " * (cw - str_width(c)) for c in cells[i:i + per_row])
                        .rstrip())
        mods = sum(1 for o in occs if o.role == "moderator")
        vis = sum(1 for o in occs if o.role == "visitor")
        rows.append(f"{win.name}: Total of {len(occs)} nicks "
                    f"[{mods} moderators, {len(occs) - mods - vis} participants, {vis} visitors]")
        return "\n".join(rows)

    def cmd_names(self, args: str, win: Window):
        target = win
        if args.strip():
            room = self.resolve_room(args)
            target = self.room_window(str(room)) if room else None
        if not target or target.kind != "room":
            self.print_error(win, "Not in a room (usage: /names [room])")
            return
        self.print_info(win, self.names_text(target), level=0)

    def cmd_whois(self, args: str, win: Window):
        nick = args.strip()
        if win.kind != "room" or nick not in win.occupants:
            self.print_error(win, "Usage: /whois <nick> (in a room)")
            return
        o = win.occupants[nick]
        lines = [f"{o.nick} [{o.jid or 'jid hidden'}]",
                 f" role       : {o.role or '-'}",
                 f" affiliation: {o.affiliation or '-'}",
                 f" presence   : {o.show or 'available'}" + (f" ({o.status})" if o.status else "")]
        self.print_info(win, "\n".join(lines), level=0)

    def cmd_list(self, args: str, win: Window):
        service = args.strip() or self.muc_service
        if not self.connected:
            self.print_error(win, "Not connected")
            return

        async def run():
            try:
                iq = await self.xmpp.plugin["xep_0030"].get_items(jid=service, timeout=10)
            except Exception as e:
                self.print_error(win, f"Room list failed: {e}")
                return
            items = iq["disco_items"]["items"]
            if not items:
                self.print_info(win, f"No public rooms on {service}", level=0)
                return
            rows = [f"Rooms on {service}:"]
            for jid, _node, name in sorted(items):
                rows.append(f"  {self.room_name(JID(jid)):<24} {name or ''}")
            self.print_info(win, "\n".join(rows), level=0)
        asyncio.ensure_future(run())

    def cmd_win(self, args: str, win: Window):
        a = args.strip().lower()
        if a.isdigit():
            n = int(a) - 1
            if 0 <= n < len(self.windows):
                self.switch_to(self.windows[n])
            else:
                self.print_error(win, f"No window {a}")
        elif a == "next":
            self.on_key("C-n")
        elif a == "prev":
            self.on_key("C-p")
        elif a == "close":
            self.cmd_close("", win)
        else:
            rows = ["Windows:"] + [f"  {i + 1:>2}: {w.name}" + (" (current)" if w is win else "")
                                   for i, w in enumerate(self.windows)]
            self.print_info(win, "\n".join(rows), level=0)

    def cmd_clear(self, args: str, win: Window):
        win.lines.clear()
        win.scroll = 0

    def cmd_nicklist(self, args: str, win: Window):
        self.settings["nicklist"] = not self.settings["nicklist"]

    def cmd_copy(self, args: str, win: Window):
        self.loop.call_soon(self.enter_copy_mode)

    def cmd_paste(self, args: str, win: Window):
        a = args.strip().lower()
        self.toggle_paste(True if a == "on" else False if a == "off" else None)
        self.print_info(win, "Paste mode " + ("ON: Enter inserts a newline, Ctrl-S or "
                                              "Alt-Enter sends" if self.paste_mode
                                              else "OFF"), level=0)

    def cmd_set(self, args: str, win: Window):
        name, _, value = args.strip().partition(" ")
        if not name:
            rows = ["Settings:"] + [f"  {k} = {v}" for k, v in self.settings.items()]
            self.print_info(win, "\n".join(rows), level=0)
            return
        if name not in self.settings:
            self.print_error(win, f"Unknown setting: {name}")
            return
        if not value:
            self.print_info(win, f"{name} = {self.settings[name]}", level=0)
            return
        cur = self.settings[name]
        try:
            if isinstance(cur, bool):
                if value.lower() not in ("on", "off", "true", "false", "yes", "no", "1", "0"):
                    raise ValueError("expected on/off")
                new = value.lower() in ("on", "true", "yes", "1")
            elif isinstance(cur, int):
                new = int(value)
                if name == "private_quiet" and new < 0:
                    raise ValueError("expected minutes >= 0")
            else:
                new = value
                if name in SETTING_CHOICES and new not in SETTING_CHOICES[name]:
                    raise ValueError("one of " + ", ".join(SETTING_CHOICES[name]))
                if name == "timestamp_format":
                    now().strftime(new)
        except ValueError as e:
            self.print_error(win, f"Bad value for {name}: {e}")
            return
        self.settings[name] = new
        self.print_info(win, f"{name} = {new}", level=0)

    def cmd_help(self, args: str, win: Window):
        self.print_help(win)

    def cmd_reconnect(self, args: str, win: Window):
        self.auth_failed = False

        async def run():
            if self.connected:
                self.reconnecting = True
                await self.xmpp.disconnect(wait=1.0)
            self.connect()
        asyncio.ensure_future(run())

    def cmd_quit(self, args: str, win: Window):
        asyncio.ensure_future(self.quit(args.strip()))

    async def quit(self, message: str = ""):
        if self.quitting:
            return
        self.quitting = True
        try:
            if self.xmpp:
                self.xmpp.cancel_connection_attempt()
                if self.connected:
                    for rw in self.windows:
                        if rw.kind == "room" and rw.joined:
                            self.leave_room(rw, message)
                    if message:
                        self.xmpp.send_presence(ptype="unavailable", pstatus=message)
                    await asyncio.wait_for(self.xmpp.disconnect(wait=1.0), 3)
        except Exception:
            pass
        if self.done and not self.done.done():
            self.done.set_result(True)

    # ------------------------------------------------------- XMPP handlers

    async def on_session_start(self, _event):
        self.connected = True
        self.auth_failed = False
        self.print_info(self.status, f"Connected as {self.xmpp.boundjid}")
        self.xmpp.send_presence(**self.presence_kwargs())
        for rw in self.windows:
            if rw.kind == "room" and rw.want_join:
                rw.joined = False
                rw.occupants.clear()
                rw.topic_seen = False
                rw.join_attempts = 0
                rw.my_nick = rw.my_nick or self.nick
                since = next((ln.ts for ln in reversed(rw.lines)
                              if ln.kind in ("msg", "action") and not ln.own), None)
                self.print_info(rw, f"Joining {rw.key} as {rw.my_nick}...")
                self.send_join(rw, since=since)
        try:
            await self.xmpp.get_roster(timeout=10)
        except Exception as e:
            self.print_error(self.status, f"Roster fetch failed: {e!r}")

    def on_disconnected(self, reason):
        was = self.connected
        self.connected = False
        for rw in self.windows:
            if rw.kind == "room":
                if rw.joined:
                    self.print_info(rw, "Disconnected from server")
                rw.joined = False
        if self.quitting:
            return
        if self.reconnecting:
            self.reconnecting = False
            return
        if self.auth_failed:
            self.print_error(self.status, "Not reconnecting automatically. "
                                          "Use /reconnect to retry.")
            return
        if was:
            self.print_error(self.status, f"Disconnected ({reason or 'connection lost'}); "
                                          "reconnecting in 5s...")
            self.loop.call_later(5, lambda: (not self.connected and not self.quitting
                                             and self.connect()))
        self.schedule_redraw()

    def on_connection_failed(self, error):
        self.print_error(self.status, f"Connection to {self.server}:{self.port} failed: "
                                      f"{error}; retrying...")

    def on_failed_auth(self, _event):
        self.auth_failed = True
        self.print_error(self.status, "Authentication failed (check JID and password)")

    def on_tls_required(self, _event):
        self.auth_failed = True
        self.print_error(self.status, "The server requires TLS (STARTTLS), which xmppc does "
                                      "not do. Set c2s_require_encryption = false for this "
                                      "host in the server config, then /reconnect.")
        self.xmpp.disconnect(wait=0.5)

    def on_stream_error(self, err):
        cond = err["condition"]
        self.print_error(self.status, f"Stream error from server: {cond}"
                                      + (f" ({err['text']})" if err["text"] else ""))
        if cond == "conflict":
            # another client logged in with our full JID; reconnecting would
            # just kick it off in turn
            self.auth_failed = True
            self.print_error(self.status, f"Another client logged in as {self.xmpp.boundjid}. "
                                          "Use -r/--resource to pick a different resource.")

    def msg_time(self, msg) -> tuple[dt.datetime, bool]:
        d = msg.xml.find(NS_DELAY)
        if d is not None and d.get("stamp"):
            try:
                return dt.datetime.fromisoformat(d.get("stamp")).astimezone(), True
            except ValueError:
                pass
        return now(), False

    def on_message(self, msg):
        if msg["type"] in ("groupchat", "error"):
            return
        body = msg["body"]
        if not body:
            return                   # chat states, receipts, etc.
        frm = msg["from"]
        ts, delayed = self.msg_time(msg)
        text = sanitize(body)
        if not frm.user:             # server message
            self.add_line(self.status, Line(ts, "msg", text, nick=str(frm)), 2)
            return
        room = self.room_window(frm.bare)
        if room is not None and frm.resource:
            key, name, mynick = str(frm), frm.resource, room.my_nick
        else:
            key, name, mynick = frm.bare, self.peer_name(frm), self.nick
        win = self.query_window(key, name)
        action = text.startswith("/me ")
        if action:
            text = text[4:]
        hil = mentions(text, mynick) or (mynick != self.nick and mentions(text, self.nick))
        self.add_line(win, Line(ts, "action" if action else "msg", text, nick=name,
                                hilight=hil, delayed=delayed), 3 if hil else 2)
        if delayed:
            return
        # In a private chat, ring for the first message, and after that only
        # once no message went either way for `private_quiet` minutes.
        t = time.monotonic()
        first = win.last_activity is None
        idle = not first and t - win.last_activity >= self.settings["private_quiet"] * 60
        win.last_activity = t
        if (first or idle) and (hil or self.settings["bell_on_private"]):
            self.notify()

    def on_message_error(self, msg):
        frm = msg["from"]
        win = self.room_window(frm.bare) or self.find_window(str(frm)) or \
            self.find_window(frm.bare) or self.status
        err = msg["error"]
        self.print_error(win, f"Message to {frm} failed: {err['condition']}"
                              + (f" ({err['text']})" if err["text"] else ""))

    def on_groupchat_message(self, msg):
        frm = msg["from"]
        win = self.room_window(frm.bare)
        body = msg["body"]
        if win is None or not body:
            return
        if msg["id"] and msg["id"] in self.sent_ids:
            self.sent_ids.discard(msg["id"])
            return                   # reflection of a message we already showed
        ts, delayed = self.msg_time(msg)
        nick = frm.resource
        text = sanitize(body)
        if not nick:
            self.print_info(win, text, level=2, ts=ts)
            return
        win.last_spoke[nick] = ts.timestamp()
        own = nick == win.my_nick
        action = text.startswith("/me ")
        if action:
            text = text[4:]
        hil = not own and (mentions(text, win.my_nick) or
                           (win.my_nick != self.nick and mentions(text, self.nick)))
        self.add_line(win, Line(ts, "action" if action else "msg", text, nick=nick,
                                own=own, hilight=hil, delayed=delayed),
                      3 if hil else 2)
        if hil and not delayed:
            self.notify()

    def on_groupchat_subject(self, msg):
        frm = msg["from"]
        win = self.room_window(frm.bare)
        if win is None:
            return
        subject = sanitize(msg["subject"] or "")
        win.topic = subject.replace("\n", " ")
        ts, delayed = self.msg_time(msg)
        if not win.topic_seen:
            win.topic_seen = True
            if subject:
                self.print_info(win, f"Topic for {win.name}: {subject}")
                if frm.resource:
                    self.print_info(win, f"Topic set by {frm.resource}"
                                    + (f" [{ts:%a %b %d %H:%M:%S %Y}]" if delayed else ""))
        else:
            who = frm.resource or "The room"
            self.print_info(win, f"{who} changed the topic of {win.name} to: {subject}")
        self.schedule_redraw()

    def rename_pm(self, room: str, old: str, new: str):
        w = self.find_window(f"{room}/{old}")
        if w and w.kind == "query":
            w.key, w.name = f"{room}/{new}", new
            self.print_info(w, f"{old} is now known as {new}")

    def on_muc_presence(self, pr):
        if pr["type"] == "error":
            return
        frm = pr["from"]
        win = self.room_window(frm.bare)
        nick = frm.resource
        if win is None or not nick:
            return
        muc = pr["muc"]
        codes = muc["status_codes"]
        is_self = 110 in codes

        if pr["type"] == "unavailable":
            occ = win.occupants.pop(nick, None)
            if 303 in codes:
                new = muc["item_nick"]
                if occ:
                    occ.nick = new
                    win.occupants[new] = occ
                if nick in win.last_spoke:
                    win.last_spoke[new] = win.last_spoke.pop(nick)
                if is_self or nick == win.my_nick:
                    win.my_nick = new
                    self.print_info(win, f"You're now known as {new}")
                else:
                    self.print_info(win, f"{nick} is now known as {new}")
                self.rename_pm(win.key, nick, new)
                return
            item = muc["item"]
            reason = item["reason"] or pr["status"]
            actor = item["actor"]["nick"] if item.xml.find(
                "{http://jabber.org/protocol/muc#user}actor") is not None else ""
            rtext = f" [{reason}]" if reason else ""
            if 307 in codes or 301 in codes:
                verb = "banned" if 301 in codes else "kicked"
                by = f" by {actor}" if actor else ""
                if is_self:
                    win.joined = win.want_join = False
                    win.occupants.clear()
                    self.print_error(win, f"You have been {verb} from {win.name}{by}{rtext}")
                else:
                    self.print_info(win, f"{nick} was {verb} from {win.name}{by}{rtext}")
            elif is_self:
                if win.joined:
                    win.joined = win.want_join = False
                    win.occupants.clear()
                    self.print_error(win, f"You have been removed from {win.name}{rtext}")
            elif win.joined:
                jid = f" [{occ.jid}]" if occ and occ.jid else ""
                self.print_info(win, f"{nick}{jid} has left {win.name}{rtext}")
            self.schedule_redraw()
            return

        occ = win.occupants.get(nick)
        new_occ = occ is None
        if new_occ:
            occ = win.occupants[nick] = Occupant(nick)
        old_role = occ.role
        occ.role, occ.affiliation = muc["role"], muc["affiliation"]
        j = muc["jid"]
        if j and j.bare:
            occ.jid = str(j.bare)
        occ.show, occ.status = pr["show"], pr["status"]

        if is_self:
            win.my_nick = nick
            if not win.joined:
                win.joined = True
                win.join_attempts = 0
                self.print_info(win, f"You have joined {win.name}"
                                + (" (new room created)" if 201 in codes else ""))
                self.print_info(win, self.names_text(win))
        elif new_occ and win.joined:
            jid = f" [{occ.jid}]" if occ.jid else ""
            self.print_info(win, f"{nick}{jid} has joined {win.name}")
        elif old_role and old_role != occ.role and win.joined:
            self.print_info(win, f"{nick} is now a {occ.role}")
        self.schedule_redraw()

    def on_presence_error(self, pr):
        frm = pr["from"]
        win = self.room_window(frm.bare)
        cond, etext = pr["error"]["condition"], pr["error"]["text"]
        detail = cond + (f" ({etext})" if etext else "")
        if win is None:
            self.print_error(self.status, f"Presence error from {frm}: {detail}")
            return
        if not win.joined:
            if cond == "conflict" and win.join_attempts < 3:
                win.join_attempts += 1
                old, win.my_nick = win.my_nick, win.my_nick + "_"
                self.print_info(win, f"Nick {old} is in use, trying {win.my_nick}")
                self.send_join(win)
                return
            win.want_join = False
            self.print_error(win, f"Cannot join {win.name}: {detail}")
        else:
            if cond == "conflict":
                self.print_error(win, f"Nick {frm.resource} is already in use in {win.name}")
            else:
                self.print_error(win, f"Error from {win.name}: {detail}")


COMMANDS = {
    "join": App.cmd_join, "part": App.cmd_part, "close": App.cmd_close,
    "nick": App.cmd_nick, "away": App.cmd_away, "back": App.cmd_back,
    "msg": App.cmd_msg, "query": App.cmd_query, "me": App.cmd_me, "say": App.cmd_say,
    "topic": App.cmd_topic, "names": App.cmd_names, "whois": App.cmd_whois,
    "list": App.cmd_list, "win": App.cmd_win, "clear": App.cmd_clear,
    "nicklist": App.cmd_nicklist, "copy": App.cmd_copy, "paste": App.cmd_paste,
    "set": App.cmd_set, "help": App.cmd_help, "reconnect": App.cmd_reconnect,
    "quit": App.cmd_quit,
}
ALIASES = {"j": "join", "leave": "part", "wc": "close", "window": "win", "w": "win",
           "q": "query", "exit": "quit", "t": "topic", "n": "names", "wi": "whois",
           "m": "msg", "h": "help"}


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="irssi-flavoured plaintext XMPP client (PoC)")
    ap.add_argument("jid", nargs="?", default=os.environ.get("XMPP_JID"),
                    help="your JID, e.g. alice@localhost (env XMPP_JID)")
    ap.add_argument("-p", "--password", default=os.environ.get("XMPP_PASSWORD"),
                    help="password (env XMPP_PASSWORD; prompted if missing)")
    ap.add_argument("-s", "--server", help="host to connect to (default: JID domain)")
    ap.add_argument("-P", "--port", type=int, default=5222)
    ap.add_argument("-n", "--nick", help="default nick for rooms (default: JID localpart)")
    ap.add_argument("-m", "--muc", help="MUC service (default: conference.<domain>)")
    ap.add_argument("-j", "--join", action="append", default=[], metavar="ROOM",
                    help="room to join on connect (repeatable)")
    ap.add_argument("-r", "--resource", default=f"xmppc-{os.urandom(3).hex()}",
                    help="XMPP resource (default: xmppc-<random>)")
    ap.add_argument("--debug-log", metavar="FILE",
                    help="enable logging: write a full protocol debug log to FILE "
                         "(includes message contents and auth exchanges) and show "
                         "warnings in the status window. Off by default.")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("xmppc needs a terminal")
    jid_s = args.jid or input("JID: ").strip()
    try:
        jid = JID(jid_s)
    except InvalidJID as e:
        sys.exit(f"Invalid JID {jid_s!r}: {e}")
    if not jid.user:
        sys.exit("JID must be of the form user@domain")
    if not jid.resource:
        jid = JID(f"{jid.bare}/{args.resource}")
    password = args.password or getpass.getpass(f"Password for {jid.bare}: ")

    app = App(args, jid, password)
    root = logging.getLogger()
    root.handlers.clear()
    ui_handler = None
    if args.debug_log:
        logging.disable(logging.NOTSET)
        root.setLevel(logging.DEBUG)
        ui_handler = UILogHandler(app)
        root.addHandler(ui_handler)
        fh = logging.FileHandler(args.debug_log)
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(fh)
    else:
        root.addHandler(logging.NullHandler())   # nothing logged anywhere

    saved_tty = termios.tcgetattr(0)
    scr = curses.initscr()
    try:
        curses.noecho()
        curses.raw()
        scr.keypad(False)
        try:
            curses.start_color()
            curses.use_default_colors()
        except curses.error:
            pass
        app.attach_screen(scr)
        os.write(1, b"\x1b[?2004h")        # bracketed paste on
        asyncio.run(app.run())
    finally:
        if ui_handler:
            root.removeHandler(ui_handler)
        app.scr = None
        os.write(1, b"\x1b[?2004l\x1b[?25h")
        if app.copy_mode:
            os.write(1, b"\x1b[?1049l")
        try:
            curses.noraw()
            curses.echo()
            curses.endwin()
        except curses.error:
            pass
        os.set_blocking(0, True)
        termios.tcsetattr(0, termios.TCSADRAIN, saved_tty)


if __name__ == "__main__":
    main()
