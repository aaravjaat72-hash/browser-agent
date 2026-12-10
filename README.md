# browser-agent
GitHub Actions browser agent (Playwright + NVIDIA models) controlled from a private web chat app.
Public repo: no secrets or cookies in files. Actions secrets: NVIDIA_API_KEY, APP_URL, JOB_SECRET, SITE_SECRETS (JSON).
Captchas are never solved by code: the job pauses and the human acts on the live preview.

## Chat backend switch (Nova -> Hermes)

The web chat box can be served by either pipeline, chosen at start-up:

- `NOVA_BACKEND=hermes` (set in `/root/nova.env` on the box): `/api/send` forwards the turn to
  Hermes Agent's OpenAI-compatible API at `127.0.0.1:8642` and stores Hermes' reply in the same
  chat thread. Hermes brings its own tools, including the ported Nova tools as an MCP server.
- unset (default): Nova's own pipeline runs exactly as before.

Flip back to Nova in one command: `rm /root/nova.env && sh /tmp/deploy.sh`.
Flip to Hermes: `printf 'export NOVA_BACKEND=hermes\n' > /root/nova.env && sh /tmp/deploy.sh`.

Hermes' gateway must be up for the Hermes backend; it runs under
`/root/hermes-gateway-keepalive.sh` (restart loop, no idle-exit), started by `start-nova.sh`.
