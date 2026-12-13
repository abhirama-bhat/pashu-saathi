# PASHU SAATHI progress and decision log

## 13 December submission hardening

- Baseline: deployed Telegram and Vercel reviewer flow, published GitHub revision `7b6ca05`. The baseline working tree is checkpointed privately as `6ff6ef6` on `codex/submission-hardening`.
- Stage 1A: First-screen Emergency Contact, immediate display of authorized contacts, and an emergency request path without animal registration or standard-report consent. Telegram and web acceptance enforce the same delivered-offer check. In-flight retry completion can no longer overwrite a human acceptance.
- Safety scope: Emergency priority is an explicit farmer action. Clinical urgency, AI emergency detection, clinical follow-up questions, and Lyzr disease inference remain disabled without the veterinary approval described in the safety rules.
- Stage 1B: Normal and emergency cases prompt for an optional one-time Telegram location. A landmark and Skip are available. Exact coordinates and typed landmarks are case-scoped and only returned to the assigned reviewer. Existing databases add the location table on startup.
- Stage 1C: Farmer-triggered requests use persisted emergency windows by default. The scheduler alerts the configured priority group at entry, the regular group after five minutes, and closes the offer window after fifteen minutes. Expired offers cannot be accepted. The dashboard sorts these requests first using an explicit farmer-request label. The ordered path remains available for rollback configuration.
- Next core work: ordinary-case broadcast, general locality visibility, fully connected farmer profile/contact sharing, and live validation on a protected evaluation dataset.
- Stage 2A: A successful consultation quote creates one commission obligation in the same database transaction. The default rate is 5%, stored with the quote. Calculated and collected amounts are separate. Admin review, collection entry, and fee correction remain pending.
- Subsequent work: unified authenticated role dashboards, cooperative access and locality-based vaccination campaigns, confirmation reminders, commission management, visual polish, and clean-rehearsal deployment verification. Use a separate dataset for evaluation and keep credentials private.
- The live deployment and database have not been changed in this iteration. Final reset and deployment are gated on a verified replacement.
- Verification: 83 local automated tests passed with synthetic records and mocked messaging. The suite covers emergency entry, the five- and fifteen-minute boundaries, stale acceptance, acceptance during retries, assigned-only location access and one uncollected commission per quote. The dashboard JavaScript passed syntax checks. Live integrations and browser behavior for the candidate are unverified.
