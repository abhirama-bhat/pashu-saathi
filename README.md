# Pashu Saathi

Pashu Saathi is a Kannada-first hackathon prototype for livestock reporting and human review. A farmer submits a report in Telegram. A reviewer gets the alert in Telegram and uses the web dashboard to acknowledge the case, quote a simulated cash fee, and record the outcome. The farmer gets updates in the same chat.

[Open the production dashboard](https://pashu-saathi-reviewer.vercel.app/)

## How the demo works

1. **Farmer:** Start a private chat with the bot. It creates a farmer record automatically and shows the consent prompt. Select or register an animal by name, then send a photo, voice note, or text.
2. **Reviewer:** Send `/start` to see your registered contact ID and dashboard button. Sign in using the OTP sent to your Telegram chat. Open the assigned case and acknowledge it.
3. **Follow-up:** The reviewer enters a simulated cash quote and can record an outcome. The farmer receives the acknowledgement and quote in Telegram. Completed cases can be found in the dashboard’s animal history.

**Get human help now** sends a request directly to the reviewer workflow and skips animal registration and photo analysis. Clinical urgency scoring is disabled. Reporting is free, and the demo collects no payment.

## Architecture

```mermaid
flowchart LR
    Farmer([Farmer]) -->|Report| Bot[Telegram bot on Azure]
    Bot -->|Status and cash quote| Farmer
    Bot -->|Telegram alert| Reviewer([Reviewer])
    Reviewer -->|Review the case| Web[Reviewer dashboard on Vercel]
    Web <-->|Assigned cases and actions| API[Reviewer API on Azure]
    API -->|Telegram OTP| Reviewer
    Bot <--> DB[(SQLite case and herd records)]
    API <--> DB
    AI[Local photo worker on Azure] <--> DB
```

| Part | Runs on | What it does |
|---|---|---|
| Telegram bot | Azure, `python -m app.bot` | Farmer intake, herd book, reminders, reviewer alerts, and farmer status updates. APScheduler handles background jobs. |
| Voice and text processing | Azure, inside the bot | Faster-Whisper transcribes locally. Lyzr extracts directly stated quotes when configured. Python validates the result and controls the workflow. |
| Photo worker | Azure, `python -m app.demo_vision` | Runs local Qwen2.5-VL through Ollama. Unverified model suggestions are for the demo reviewer only. |
| Reviewer API and SQLite | Azure, `python -m app.reviewer_api` | Delivers Telegram OTPs, checks case assignments, and saves reviewer actions to the same case records used by the bot. |
| Reviewer webpage | Vercel, `reviewer-web/` | HTML, CSS, and JavaScript. Vercel forwards API requests through a tunnel to the Azure reviewer API. |

## Follow a report through the code

1. [Telegram intake](app/bot.py) identifies the farmer or reviewer, checks consent, and opens the appropriate menu. [Fixed voice intents](app/intents.py), [language selection](app/language.py), and [reply templates](data/templates.json) support the chat.
2. [Report processing](app/pipeline.py) uses [local transcription](app/transcription.py) and [validated quote extraction](app/llm.py) for voice and text. [The photo worker](app/demo_vision.py) handles standard photo reports. The [triage gate](app/triage.py) uses the [disabled clinical rules](data/rules.json).
3. [Case storage](app/db.py) links the report to the animal. [Reviewer routing](app/escalation.py) delivers it in Telegram, and [scheduled jobs](app/scheduler.py) handle retries, reminders, and farmer updates.
4. The dashboard’s [case interface](reviewer-web/portal.js) calls the [reviewer API](app/reviewer_api.py). [Vercel rewrites](reviewer-web/vercel.json) forward those requests to Azure. Telegram and the dashboard share the same case, so acknowledgement and fee updates return to the farmer’s chat.

The bot, photo worker, and reviewer API share [application configuration](app/config.py), the same SQLite file, and the same attachment directory on Azure.

## Run the source

The submission candidate adds one-time case location sharing, emergency contact windows and commission calculation. Location is optional and visible only to the assigned reviewer. Emergency timing is an operational contact schedule. The initial group has five minutes, the regular group is added for a further ten minutes, and expired offers cannot be accepted. Commission is recorded separately from offline collection.

1. Use Python 3.12 and install `requirements.txt` in a virtual environment.
2. Copy `.env.example` to `.env`. Set your Telegram token, consenting reviewer roster, and OTP contact mapping. Set `OPEN_FARMER_REGISTRATION=1` for automatic private-chat farmer registration. Reviewer accounts use the reviewer flow.
3. Start the bot and reviewer API using the commands above. For a separate Vercel deployment, set the rewrite targets in `reviewer-web/vercel.json` to your own HTTPS reviewer API gateway. The running API binds to loopback on port 8504.
4. To enable photo analysis, run Ollama with `qwen2.5vl:3b` on loopback and set `TELEGRAM_ROLEPLAY_PHOTOS_AFTER` to a UTC ISO 8601 cutoff before starting the photo worker.

The live deployment uses `ANALYZE_REGISTERED_FARMER_PHOTOS=1`. Registered farmers can submit standard photo reports for analysis after accepting the photo-processing notice. A restricted rehearsal can use `PHOTO_ANALYSIS_CHAT_IDS` with automatic photo eligibility disabled.

Validate the candidate in a separate local environment with `python -m unittest discover -s tests -q`. Test transports are mocked. The candidate uses additive SQLite tables on startup.

The candidate broadcasts ordinary cases to the regular reviewer roster by default. A reviewer needs a recorded delivery to accept. The first acceptance is exclusive, and an unanswered standard case remains open.

The candidate uses one OTP sign-in for the reviewer, administrator and cooperative views. Configure the owner through private `STAFF_ACCOUNTS` as a JSON object keyed by login contact. Each bootstrap entry has a Telegram `chat_id` and a `role` of `admin` or `cooperative`. With `MANAGE_STAKEHOLDER_ACCOUNTS=1`, administrators can provision consenting reviewer and cooperative accounts, select priority emergency reviewers, and set cooperative service areas and reviewer associations. Bootstrap accounts remain managed through private configuration. Only opted-in household activity is counted in cooperative reports. Cooperative staff can recommend a consenting reviewer. Approval and account provisioning are separate administrator actions.

The assigned reviewer can correct a cash quote before recording an outcome. The farmer receives a correction notice. Administrators can configure the commission rate for new quotes and record offline collections. Existing obligations retain their original rate through later corrections.

For release rehearsal, use a separate Telegram bot token, checkout, SQLite file, and API port. Set `REVIEWER_DASHBOARD_URL` on that bot to the protected Vercel preview. Use consenting accounts to check Telegram OTP, standard and emergency reports, acknowledgement, and cash quotes before promoting the preview. Configure separate staff accounts to rehearse their role-specific actions. Use a public GitHub issue or README for the project link and a private evaluator channel for access details.

Farmer onboarding stores the name, phone number and optional service locality after consent. Contact details are shared only with the assigned reviewer while consent is active. The service locality is a separate field from case location. Use `/locality` to change it, `/deleteprofile` to remove contact details, or **Herd Book → Cooperative sharing** to control inclusion in aggregate results.

The repository contains application source, static dashboard assets, and configuration templates. Keep real credentials, account lists, case data, and model files in private runtime storage.
