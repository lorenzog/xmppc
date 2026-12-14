# xmppc

**VIBE-CODED SOFTWARE**

Proof-of-concept terminal XMPP client with an irssi look and feel. It speaks
**plaintext XMPP only** (no TLS), so it is meant for local servers.

Requires Python 3.10+, `slixmpp` and the standard library `curses`.

Nothing is logged by default: no log files and no logging output. `--debug-log FILE` turns logging on for troubleshooting. The log is a full protocol trace, including message contents and the auth exchange.

```
./xmppc.py alice@localhost -j test            # prompts for the password
XMPP_PASSWORD=secret ./xmppc.py alice@localhost -n ali -j test -j dev
./xmppc.py --help
```

The resource defaults to `xmppc-<random>` so that two running clients don't replace each other's session. If the server reports a resource conflict, xmppc stops auto-reconnecting instead of fighting the other client.

Rooms given as `test` or `#test` resolve to `test@conference.<domain>`
(override with `-m/--muc`).

## Screen

```
 #test: topic of the room                                   <- topic bar
14:02:11 -!- bob [bob@localhost] has joined #test     │@alice
14:02:15 <bob> alice: look at this                    │ bob
14:02:20 <alice> thanks                               │
 [14:02] [alice] [2:#test(2)] [Act: 3] [PASTE...]           <- status bar
[#test] _                                                   <- input
```

Timestamps come from the server for history and other delayed messages, and
"Day changed" lines separate days. The status bar's `Act:` list colours
windows by activity: events, messages, and (magenta) mentions of your nick.

## Features

| Feature | How |
|---|---|
| Timestamps | on every line; `/set timestamp_format %H:%M` |
| Nick list | right pane in rooms (`@` moderator, blue = away); `/nicklist` toggles it, `/names`, `/whois` |
| Copy mode | **F2** or `/copy`. The curses UI is suspended and the window's text is printed raw to the terminal, full width, with no nick list, no bars and no updates while you're in it. Multi-line messages appear exactly as sent, and long lines are soft-wrapped by the terminal, so a mouse selection copies them as one line. `t` toggles timestamps and nicks (bodies only), PgUp/PgDn/arrows scroll, `q`/Esc/F2 exits. Messages that arrive in the meantime are shown when you exit. |
| Paste mode | **F3** or `/paste [on/off]`. Enter inserts a newline and **Ctrl-S** (or Alt-Enter) sends the whole buffer as one multi-line message. Bracketed paste is honoured even outside paste mode: pasted newlines never send, and you press Enter to send the pasted block. |
| Notifications | the terminal bell rings and/or the screen flashes **only when your nick is mentioned** (not for history). `/set bell both\|beep\|flash\|off`; Private messages notify too (`/set bell_on_private off` to stop): always on the first message of a chat, then only after the chat has been idle (no message either way) for `/set private_quiet <minutes>` (default 10; 0 = every message). |

## Commands

`/join <room>[/nick] [password]`, `/part [room] [reason]`, `/nick <new>` (changes
your nick in every room), `/away [msg]`, `/back`, `/msg <nick|jid> <text>`,
`/query <nick|jid>`, `/me`, `/topic [text]`, `/names`, `/whois <nick>`,
`/list`, `/win <n|next|prev|list>`, `/close`, `/clear`, `/set`, `/reconnect`,
`/quit [msg]`, `/help`. `//text` sends `/text` literally.

Inside a room, `/msg nick` and `/query nick` open a private chat with that occupant.

Keys: Alt-1..0, **Esc then 1..0** (Esc works as Alt for the next key, irssi style, within 2s), or Ctrl-N/Ctrl-P switch windows, PgUp/PgDn scroll, Tab
completes nicks and commands, Up/Down step through history (or move between
lines of a multi-line input), and Ctrl-A/E/U/K/W/Y edit the input like Emacs.
Ctrl-C clears the input, and `/quit` exits.

## Test server setup (Prosody)

`prosody/localhost.cfg.lua` sets up a `localhost` virtual host that allows
authentication without TLS, plus a `conference.localhost` component for group
chats. In that component, new rooms are usable immediately and joining replays
up to 50 messages of history. These steps were tested with Prosody 13 on Debian.

> Warning: this config allows plaintext logins. Only run it on a machine or
> network you trust.

1. Install Prosody:

   ```
   sudo apt install prosody
   ```

2. Install the virtual host config. On Debian,
   `/etc/prosody/conf.d/localhost.cfg.lua` is a symlink to
   `/etc/prosody/conf.avail/localhost.cfg.lua`, so this replaces the stock file:

   ```
   sudo install -m 640 -o root -g prosody prosody/localhost.cfg.lua \
        /etc/prosody/conf.avail/localhost.cfg.lua
   ```

3. Optional: accept client connections only from this machine. `c2s_interfaces`
   is a global option: Prosody ignores it inside a `VirtualHost` block. Add it
   near the top of `/etc/prosody/prosody.cfg.lua`, before any `VirtualHost`
   line:

   ```lua
   c2s_interfaces = { "127.0.0.1", "::1" }
   ```

4. Check the config and restart Prosody:

   ```
   sudo prosodyctl check config
   sudo systemctl restart prosody
   ```

5. Create test accounts:

   ```
   sudo prosodyctl register alice localhost alicepw
   sudo prosodyctl register bob localhost bobpw
   ```

6. Connect. Use two terminals to chat with yourself:

   ```
   ./xmppc.py alice@localhost -p alicepw -j test
   ./xmppc.py bob@localhost -p bobpw -j test
   ```

### Troubleshooting

- **"The server requires TLS (STARTTLS)"**: the host still has
  `c2s_require_encryption` enabled. Check that step 2 replaced the right file
  (`ls -l /etc/prosody/conf.d/`), then restart Prosody.
- **"Authentication failed"**: check the account exists and the password is
  right. Reset it with `sudo prosodyctl passwd alice@localhost`.
- **"Another client logged in as ..."**: two clients are using the same full
  JID. Pass a different `-r/--resource` to one of them.
- **Can't change the topic**: by default only room moderators can. The user who
  created the room is its owner and a moderator.
- Prosody's own log is at `/var/log/prosody/prosody.log`.
