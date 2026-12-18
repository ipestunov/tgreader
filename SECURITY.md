# Security

- **The Telethon session file is full account takeover.** It lives outside
  version control (gitignored), should be `chmod 600`, and must never be
  committed, copied or sent anywhere.
- **The web app refuses to start on a non-loopback bind without
  `READER_WEB_USER` / `READER_WEB_PASSWORD`.** Do not remove that guard: a
  reader that can see every subscribed channel should not be reachable by
  anyone who can hit the port. For remote access, bind to `127.0.0.1` and
  use an SSH or Tailscale tunnel.
- Secrets belong in `.env` (chmod 600) or the process environment, never in
  the repository.

## Reporting a vulnerability

Please use GitHub's **Report a vulnerability** (private security advisory)
on this repository rather than opening a public issue.
