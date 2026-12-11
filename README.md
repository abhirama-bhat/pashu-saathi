# Pashu Saathi

Kannada-first Telegram demo for livestock reporting, with a Vercel reviewer portal.

Use Python 3.12 and install packages with `pip install -r requirements.txt`. Configure a private `.env` from `.env.example`. Run the bot with `python -m app.bot` and the reviewer API with `python -m app.reviewer_api`. For the role-play photo assessment, configure local Ollama with `qwen2.5vl:3b`, set `TELEGRAM_ROLEPLAY_PHOTOS_AFTER` to the rollout timestamp in ISO 8601 format, and run `python -m app.demo_vision`.

Configure reviewer accounts through the backend's private `REVIEWER_ACCOUNTS` environment variable. Deploy `reviewer-web/` to Vercel with its API rewrite pointing to your HTTPS reviewer API. The reviewer API binds to loopback and requires an HTTPS proxy or tunnel for remote access.

Role-play photo findings are unverified. Clinical urgency is disabled. Keep credentials, reports, photos, databases, and downloaded models outside Git.
