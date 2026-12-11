from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from app.config import settings


# Hard code gate: a JSON edit alone must not activate clinical urgency. Change
# only after the complete versioned review package has been approved by a
# qualified livestock veterinarian and that review is documented.
CLINICAL_TRIAGE_ACTIVATION_REVIEWED = False


@dataclass(frozen=True)
class TriageResult:
    status: str
    rule_version: str
    reason: str
    template_key: str | None = None


def evaluate(facts: dict[str, Any]) -> TriageResult:
    """Apply only exact-quote rules in a veterinarian-approved configuration."""
    try:
        config = json.loads(settings.rules_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return TriageResult("human_review_required", "unavailable", "Rules configuration is missing or invalid.")

    if not isinstance(config, dict):
        return TriageResult("human_review_required", "unavailable", "Rules configuration must be a JSON object.")

    version = config.get("version")
    if not CLINICAL_TRIAGE_ACTIVATION_REVIEWED:
        return TriageResult(
            "human_review_required",
            version if isinstance(version, str) and version.strip() else "disabled",
            "Clinical triage activation is locked pending qualified veterinarian review.",
        )

    if not isinstance(version, str) or not version.strip():
        return TriageResult("human_review_required", "unavailable", "Rules configuration has no valid version.")

    rules = config.get("rules")
    approval_is_present = all(
        isinstance(config.get(field), str) and bool(config[field].strip())
        for field in ("approved_by", "approved_at", "expires_at")
    )
    if config.get("enabled") is not True or not approval_is_present or not isinstance(rules, list) or not rules:
        return TriageResult(
            "human_review_required",
            version,
            "No active veterinarian-approved rules are configured.",
        )

    try:
        approval_date = date.fromisoformat(config["approved_at"][:10])
        expiry_date = date.fromisoformat(config["expires_at"])
    except (TypeError, ValueError):
        return TriageResult("human_review_required", version, "Rule approval dates are invalid.")
    today_utc = datetime.now(timezone.utc).date()
    if approval_date > today_utc or expiry_date < today_utc or expiry_date < approval_date:
        return TriageResult("human_review_required", version, "Rule approval is expired or invalid.")

    if not isinstance(facts, dict) or set(facts) != {"reported_quotes", "unclear_quotes"}:
        return TriageResult("human_review_required", version, "Facts are not valid for rule evaluation.")
    quotes = facts.get("reported_quotes", [])
    unclear_quotes = facts.get("unclear_quotes", [])
    if (
        not isinstance(quotes, list)
        or not isinstance(unclear_quotes, list)
        or any(not isinstance(item, str) or not item.strip() for item in quotes + unclear_quotes)
    ):
        return TriageResult("human_review_required", version, "Facts are not valid for rule evaluation.")
    if unclear_quotes:
        return TriageResult("human_review_required", version, "The extracted observations contain unresolved uncertainty.")
    if not quotes:
        return TriageResult("human_review_required", version, "No direct observation was extracted.")

    validated_rules: list[tuple[list[str], str, str | None, list[str]]] = []
    for rule in rules:
        if not isinstance(rule, dict) or not {"match_quotes", "outcome"}.issubset(rule):
            return TriageResult("human_review_required", version, "A configured rule is invalid.")
        if set(rule) - {"match_quotes", "outcome", "template_key", "conflicts_with_quotes"}:
            return TriageResult("human_review_required", version, "A configured rule contains unsupported fields.")
        match_quotes = rule.get("match_quotes")
        outcome = rule.get("outcome")
        if (
            not isinstance(match_quotes, list)
            or not match_quotes
            or not isinstance(outcome, str)
            or outcome not in {"urgent", "not_urgent"}
        ):
            return TriageResult("human_review_required", version, "A configured rule is incomplete.")
        if any(not isinstance(quote, str) or not quote.strip() for quote in match_quotes):
            return TriageResult("human_review_required", version, "A configured rule has invalid matching text.")
        conflicts_with_quotes = rule.get("conflicts_with_quotes", [])
        if not isinstance(conflicts_with_quotes, list) or any(
            not isinstance(quote, str) or not quote.strip() for quote in conflicts_with_quotes
        ):
            return TriageResult("human_review_required", version, "A configured rule has invalid conflict text.")
        template_key = rule.get("template_key")
        if outcome == "not_urgent" and (not isinstance(template_key, str) or not template_key.strip()):
            return TriageResult("human_review_required", version, "No vet-approved reply template is linked.")
        if "template_key" in rule and (not isinstance(template_key, str) or not template_key.strip()):
            return TriageResult("human_review_required", version, "A configured template key is invalid.")
        validated_rules.append((match_quotes, outcome, template_key, conflicts_with_quotes))

    matched = [
        (outcome, template_key, conflicts_with_quotes)
        for match_quotes, outcome, template_key, conflicts_with_quotes in validated_rules
        if any(quote in quotes for quote in match_quotes)
    ]
    if not matched:
        return TriageResult(
            "human_review_required",
            version,
            "No approved rule matched the reported facts.",
        )
    if any(any(conflict in quotes for conflict in conflicts) for _, _, conflicts in matched):
        return TriageResult("human_review_required", version, "Reported observations conflict under the approved rule.")
    if len({(outcome, template_key) for outcome, template_key, _ in matched}) > 1:
        return TriageResult("human_review_required", version, "Multiple matched rules conflict.")

    outcome, template_key, _ = matched[0]
    return TriageResult(outcome, version, "Matched explicitly approved rule(s).", template_key)
