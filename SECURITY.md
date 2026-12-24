# Security policy

## Reporting a vulnerability

Use GitHub's private vulnerability reporting: open this repository's **Security** tab and choose **Report a
vulnerability**. Please don't open a public issue for a vulnerability.

Include the Shiel version (the `VERSION` file), the sign-in mode (`local`, `builtin` or `cloudflare`), how Shiel
is reachable (this computer only, LAN, Tailscale, Cloudflare Tunnel), the steps to reproduce, and what an
attacker gains. Leave out data from a real deployment.

What to expect: an acknowledgement within 3 business days, a first assessment within 7 days, and for
high-severity issues a fix or a mitigation plan within 30 days. We credit reporters in the changelog if they
want it.

## Supported versions

The latest release and `main`. Older releases get fixes only for high-severity issues, if at all.

## Scope

In scope: the server (`server.py`, `shiel/`, `api_proxy.py`), the web app in `static/`, the desktop app, the
installer scripts and release downloads.

Out of scope:

- Social engineering, physical access, or an attacker who already has your OS account.
- Setups that expose Shiel on purpose without sign-in (`allow_open_admin`, `auth_mode: "local"` published to a
  network).
- Anything a signed-in admin can do by design, including running commands through Code mode.
- Problems in the coding agents Shiel can start (Claude Code, Qwen Code, others), in models, or in llama.cpp:
  report those upstream.
- Scanner output with no demonstrated impact, and denial of service from an account you already control.

Test only on your own installation. Good-faith research on your own install is welcome.

## Running Shiel safely

- Reach Shiel from other devices only with built-in sign-in or Cloudflare Access. Never set `listen` to
  `0.0.0.0` without one of them.
- Turn on two-step sign-in (Settings, Data). Admins and Code users need it from outside this computer.
- Treat every Code user as having shell access to your computer. On Linux, install bubblewrap and check that Code
  shows sessions as **Protected**; the installers don't set it up. Keep the sandbox on, and set
  `"code_sandbox": {"mode": "required"}` if you expose Shiel to the internet.
- Put Shiel behind HTTPS (a Cloudflare Tunnel or Tailscale does this) so sign-in cookies are marked secure.

Details: [Security and privacy](https://docs.shiel.app/security/) and
[Your own domain](https://docs.shiel.app/domain/).
