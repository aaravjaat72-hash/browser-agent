# browser-agent
Telegram -> GitHub Actions -> Playwright browser agent using NVIDIA models. Public repo: put NO secrets or cookies in files.
Secrets (Settings > Secrets and variables > Actions): NVIDIA_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, SITE_SECRETS (JSON), AGENT_GH_TOKEN.
Variable: VISION_MODEL (optional). The bot in bot/ runs on an always-on host. Captchas are never solved by code: the agent asks the human on Telegram.
