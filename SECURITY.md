# Security review of xmppc.py

**VIBE CODED** - PoC in poc.py

Review date: 2026-12-14. Scope: what a remote XMPP party (a contact, a room
occupant, a room service, or a remote server) can do to a user running
`xmppc.py`, in particular injecting terminal escape sequences. No fixes have
been applied yet; see *Recommended fixes* below.

## Summary

There is no known path from a crafted message to code execution. There is one
real terminal-injection hole, which only a malicious MUC service can reach,
plus several low-severity spoofing and robustness issues.

| # | Issue | Severity | Who can trigger it |
|---|---|---|---|
| 1 | Unsanitized MUC nick change reaches the terminal in copy mode | Medium | a room service (hostile or compromised server) |
| 2 | Forged `<delay>` backdates messages and suppresses notifications | Low | any sender |
| 3 | Out-of-range delay stamp drops the message (uncaught `OverflowError`) | Low | any sender |
| 4 | Fake lines and bidi tricks in message bodies | Low | any sender |
| 5 | Unbounded memory use and redraw cost from large or many messages | Low | any sender |
| 6 | Plaintext transport, readable debug log, password visible in `ps` | Local / by design | network attacker, local users |

## What already protects the client

- **XML forbids C0 controls.** XML 1.0 rejects ESC (0x1B), BEL (0x07) and
  other C0 controls except TAB, LF and CR, even as character references
  (`&#x1b;`). A classic 7-bit escape sequence cannot be delivered over XMPP.
- **C1 controls are the real channel.** U+0080–U+009F are legal in XML. They
  include 8-bit CSI (U+009B), OSC (U+009D) and ST (U+009C). Some terminals,
  xterm among them, act on these as control sequences even in UTF-8 mode.
- **Bodies and status text are sanitized.** Message bodies, room subjects, and
  everything printed through `print_info`/`print_error` (presence, kick and
  ban reasons, error text, `/names`, `/whois`, `/list`) go through
  `sanitize()`, which replaces C0 and C1 controls.
- **Sender addresses are validated.** slixmpp's JID validation (stringprep)
  rejects control characters and bidi overrides in localparts and
  resourceparts. ESC, BEL, U+009B and U+202E were all rejected in testing.
- **The curses screen is safe.** In the normal UI, curses renders control
  characters as visible text rather than passing them to the terminal.

The one place where remote text is written raw to the terminal is **copy
mode** (F2 / `/copy`): `copy_render()` sends the window name and every line
straight to `os.write(1, ...)`.

## Findings

### 1. Escape-sequence injection through a MUC nick change (Medium)

When a room announces a nick change (presence with status code 303), the new
nick is taken from `muc["item_nick"]` in `on_muc_presence`. That value is a
plain XML attribute: it is not validated as a JID resourcepart and not
sanitized. The value flows to:

- `rename_pm()`, which sets the name of the private-chat window with that
  occupant. `copy_render()` writes the window name raw in the copy-mode
  header.
- `win.my_nick`, if the room says *you* changed nick (status 110). Every line
  you send in that room, or in private chats with its occupants, then carries
  this nick, and `plain_lines()` writes it raw in copy mode.
- `Occupant.nick`. This value is shown through curses or `print_info`, which
  is safe.

**Proof of concept (offline).** Crafted stanzas were fed through the real
handlers. The PM window name and `my_nick` both became
`'x\x9d]0;pwned\x9c\x9b2J'`, which copy mode writes to the terminal.

**Who can exploit it.** Only the room service, meaning any room you join on a
hostile or compromised server. On a normal server, an occupant's own nick
change is validated as a JID and C1 characters are rejected.

**Impact (depends on the terminal).** Possible effects include setting the
window title, clearing or redrawing the screen to show fake content, OSC 8
hyperlinks, and, where the terminal allows it, OSC 52 clipboard writes. A
clipboard write could plant a malicious command for the user to paste into a
shell later. Title or status *report* sequences would feed bytes back into
xmppc's own input parser, not into a shell. No direct code execution was
found. This was tested offline only, not against real terminal emulators.

### 2. Forged timestamps suppress notifications (Low)

`msg_time()` trusts a `urn:xmpp:delay` element from any sender. A contact can:

- backdate or postdate a message's displayed timestamp, and
- mark a live message as "delayed". Delayed messages never ring the bell and
  do not update the private-chat activity timer (`private_quiet`).

### 3. Malformed delay stamp drops the message (Low)

A stamp such as `0001-01-01T00:00:00+14:00` or `9999-12-31T23:59:59-14:00`
parses, but `.astimezone()` then raises `OverflowError`. `msg_time()` only
catches `ValueError`, so the handler fails, the message is silently dropped,
and slixmpp sends an error stanza back to the sender. The same applies to room
subjects (`on_groupchat_subject`).

### 4. Spoofed lines and bidi tricks in bodies (Low)

- Bodies keep their newlines. In copy mode with timestamps and nicks on,
  `plain_lines()` prints every continuation line flush left, so a body like
  `hi\n12:00:01 <admin> please re-enter your password` looks like a separate
  message from another person. In the curses view, continuation lines are
  indented, which makes this easier to notice but not impossible to miss.
- `sanitize()` does not remove bidi controls (U+202A–U+202E, U+2066–U+2069)
  or zero-width characters (U+200B–U+200F, U+2060, U+FEFF). These allow text
  that displays differently from what it contains.

### 5. Resource exhaustion (Low)

- Each window keeps up to `MAX_LINES` (5000) lines, with no limit on the
  length of a line. Every new sender, and every occupant of a room who sends
  a private message, opens a new window. Total memory is bounded only by the
  server's stanza size and rate limits.
- `format_line()`/`wrap_text()` re-wrap visible lines on every redraw. A
  1 MB single-line body takes about 0.15 s per redraw, which makes typing
  lag.

### 6. Local and by-design issues

- **No TLS.** This is documented and intended for local servers. Anyone on
  the network path can read the password (SASL PLAIN) and all messages, and
  can inject arbitrary stanzas. That widens who can exploit findings 1–5.
- **`--debug-log FILE`** writes the full protocol trace, including the
  base64-encoded password, to a file created with the default umask, which
  is usually world-readable (0644).
- **`-p PASSWORD`** is visible to other local users through `ps` and
  `/proc`. The `XMPP_PASSWORD` variable or the interactive prompt avoid this.

## Recommended fixes

1. **Sanitize everything copy mode writes** (fixes 1, defence in depth).
   Apply `sanitize()` to the header and to every line in `copy_render()` (or
   in `plain_lines()` and to `copy_win.name`). Any future unsanitized value
   then cannot reach the terminal.
2. **Validate the new nick in nick changes** (fixes 1 at the source). In the
   status-303 branch of `on_muc_presence`, check `item_nick` by building
   `JID(f"{room}/{new}")` and catching `InvalidJID`. On failure, ignore the
   rename or fall back to `sanitize(new)`.
3. **Make `msg_time()` robust and stricter** (fixes 2 and 3).
   - Catch `(ValueError, OverflowError)`.
   - Trust `<delay>` only where it is expected: from rooms you are in (MUC
     history), from your own server or bare JID (offline messages, MAM,
     carbons). For other senders, show the current time.
   - Optionally clamp stamps that lie in the future.
4. **Harden `sanitize()` and copy-mode layout** (fixes 4).
   - Remove or replace bidi controls and zero-width characters.
   - In `plain_lines()` with prefixes on, indent continuation lines to the
     prefix width, as the curses view does.
5. **Bound resource use** (fixes 5).
   - Cap body length (for example 64 KiB) and truncate with a marker.
   - Cap the number of open query windows, or stop auto-opening windows past
     a limit.
   - Optionally cache wrapped rows per line and width.
6. **Local hygiene** (fixes 6).
   - Create the debug log with mode 0600, for example with
     `os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)` before
     attaching the handler.
   - Mention in `--help` that `-p` is visible in `ps`.
   - Keep the plaintext warning prominent. If xmppc is ever used beyond
     localhost, add STARTTLS.

Fixes 1–3 give the most benefit for the least change.
