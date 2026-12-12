# Pashu Saathi

Pashu Saathi is a Kannada-first hackathon prototype for livestock reporting and human review. A farmer submits a report in Telegram. A reviewer gets the alert in Telegram and uses the web dashboard to acknowledge the case, quote a simulated cash fee, and record the outcome. The farmer gets updates in the same chat.

[Open the reviewer dashboard](https://pashu-saathi-reviewer.vercel.app/)

## How the demo works

1. **Farmer:** Start a private chat with the bot. It creates a farmer record automatically and shows the consent prompt. Select or register an animal by name, then send a photo, voice note, or text.
2. **Reviewer:** Send `/start` to see your registered contact ID and dashboard button. Sign in using the OTP sent to your Telegram chat. Open the assigned case and acknowledge it.
3. **Follow-up:** The reviewer enters a simulated cash quote and can record an outcome. The farmer receives the acknowledgement and quote in Telegram. Completed cases can be found in the dashboard’s animal history.

**Get human help now** sends a request directly to the reviewer workflow and skips animal registration and photo analysis. Clinical urgency scoring is disabled. Reporting is free, and the demo collects no payment.

## Architecture

| Part | Runs on | What it does |
|---|---|---|
| Telegram bot | Azure, `python -m app.bot` | Farmer intake, herd book, reminders, reviewer alerts, and farmer status updates. APScheduler handles background jobs. |
| Voice and text processing | Azure, inside the bot | Faster-Whisper transcribes locally. Lyzr extracts directly stated quotes when configured. Python validates the result and controls the workflow. |
| Photo worker | Azure, `python -m app.demo_vision` | Runs local Qwen2.5-VL through Ollama for eligible allowlisted role-play cases. Unverified model suggestions are for the demo reviewer only. |
| Reviewer API and SQLite | Azure, `python -m app.reviewer_api` | Delivers Telegram OTPs, checks case assignments, and saves reviewer actions to the same case records used by the bot. |
| Reviewer webpage | Vercel, `reviewer-web/` | HTML, CSS, and JavaScript. Vercel forwards API requests through a tunnel to the Azure reviewer API. |

## Run the source

1. Use Python 3.12 and install `requirements.txt` in a virtual environment.
2. Copy `.env.example` to `.env`. Set your Telegram token, consenting reviewer roster, and OTP contact mapping. Set `OPEN_FARMER_REGISTRATION=1` for automatic private-chat farmer registration. Reviewer accounts use the reviewer flow.
3. Start the bot and reviewer API using the commands above. For a separate Vercel deployment, set the rewrite targets in `reviewer-web/vercel.json` to your own HTTPS reviewer API gateway. The running API binds to loopback on port 8504.
4. To enable allowlisted photo analysis for your own rehearsal, run Ollama with `qwen2.5vl:3b` on loopback and set `TELEGRAM_ROLEPLAY_PHOTOS_AFTER` to a UTC ISO 8601 cutoff before starting the photo worker.

With automatic farmer registration, set `PHOTO_ANALYSIS_CHAT_IDS` to the consented test farmer chats that should receive photo analysis. This setting does not change the reviewer roster or household ownership.

The repository contains application source, static dashboard assets, and configuration templates. Keep real credentials, account lists, case data, and model files in private runtime storage.
