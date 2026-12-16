# Pashu Saathi

Livestock health reports can get buried in chat, leaving farmers unsure whether anyone saw them. Pashu Saathi gives farmers a Kannada- or English-language Telegram workflow and gives vet reviewers a dashboard for acknowledgements, consultation quotes, and animal history.

## Farmer to vet

1. The farmer starts the bot, gives consent, selects or registers an animal, and submits a report.
2. An assigned reviewer receives the report, acknowledges it, and can send a simulated cash consultation quote.
3. The farmer receives the acknowledgement and quote in Telegram. The reviewer can open the case and record its outcome in the web dashboard. The farmer can revisit it under **Herd Book → Report history**.

An emergency contact request can go straight to human review without animal registration. The prototype keeps clinical urgency scoring disabled.

## Staff roles

- **Admin** manages authorized reviewer and cooperative accounts, reviewer assignments, priority routing, and the commission ledger.
- **Cooperative** manages vaccination schedules for assigned service areas and sees scoped activity for farmers who opted in.

## What we verified

In the submission rehearsal, a farmer sent a photo report in Telegram and received a simulated acknowledgement and a ₹200 consultation quote. The reviewer opened the same case in the web dashboard, and the farmer could find its recorded workflow outcome in **Herd Book → Report history**. The cooperative scheduled a test vaccination camp in its dashboard.

The demo did not verify every feature. Optional AI photo observations are unverified, not a diagnosis. No payment was collected and no veterinarian was dispatched.

Enrolled cooperative accounts can open their dashboard from the bot’s private `/start` reply. For bootstrap cooperative accounts, use the Telegram chat ID as the contact key in `STAFF_ACCOUNTS` to show the shortcut. Staff dashboard access still requires operator authorization and a Telegram one-time code.

## Run from a fresh clone

1. From the repository root, create a Python 3.12 virtual environment, activate it, and install the dependencies.

   ```sh
   python -m venv .venv
   # Activate with .\.venv\Scripts\Activate.ps1 in PowerShell or source .venv/bin/activate on macOS/Linux.
   python -m pip install -r requirements.txt
   ```

2. Copy `.env.example` to a local `.env`. Set `TELEGRAM_BOT_TOKEN` for a test bot, `ESCALATION_CHAT_IDS` and `REVIEWER_ACCOUNTS` for a consenting reviewer, and either `ALLOWED_TELEGRAM_CHAT_IDS` for one test farmer or `OPEN_FARMER_REGISTRATION=1`. Test participants should send `/start` to that bot. To test staff access, configure private `STAFF_ACCOUNTS` entries for the admin and cooperative roles. Give cooperative entries their `areas` and `reviewer_chat_ids`.
3. In one terminal run `python -m app.bot`. In a second terminal, with the same environment active, run `python -m app.reviewer_api`. Startup initializes SQLite. Both processes must run from the same checkout.
4. Serve `reviewer-web/` and proxy `/api/reviewer` and its subpaths to the API on the same origin. For example, with Caddy installed, save this as a local `Caddyfile` and run `caddy run --config Caddyfile` from the repository root. Open `http://localhost:8080`.

   ```caddyfile
   :8080 {
       bind 127.0.0.1
       handle /api/reviewer* {
           reverse_proxy 127.0.0.1:8504
       }
       handle {
           root * ./reviewer-web
           file_server
       }
   }
   ```

For hosted use, point the Vercel rewrite template at your own HTTPS API gateway and set `REVIEWER_DASHBOARD_URL` to your dashboard. Keep credentials and runtime data local. Voice reports use local Faster-Whisper for Kannada transcription. The optional photo worker is separate from the text-report setup.

## Run the tests

```sh
python -m unittest discover -s tests -q
```

The test suite uses temporary databases and mocks external messaging.
