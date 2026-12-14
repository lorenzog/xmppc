-- Prosody 13 config for local, plaintext-only XMPP testing.
-- Install as /etc/prosody/conf.d/localhost.cfg.lua (replacing the Debian
-- symlink to conf.avail/localhost.cfg.lua), then: sudo systemctl restart prosody
--
-- WARNING: allows authentication over unencrypted connections. Only use on
-- a server bound to loopback / a trusted local network.

VirtualHost "localhost"
    authentication = "internal_hashed"

    -- No TLS: don't require STARTTLS before auth, and allow PLAIN in the clear
    -- (SCRAM works without TLS too; PLAIN is a fallback).
    c2s_require_encryption = false
    allow_unencrypted_plain_auth = true
    c2s_interfaces = { "127.0.0.1", "::1" }

Component "conference.localhost" "muc"
    modules_enabled = { "muc_mam" }
    -- New rooms are usable immediately (no "room locked until configured").
    muc_room_locking = false
    restrict_room_creation = false
    muc_room_default_public = true
    muc_room_default_persistent = false
    -- Number of history messages replayed to joining occupants.
    max_history_messages = 50
