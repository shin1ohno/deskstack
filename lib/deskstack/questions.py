"""Shape of a question put to the owner (principle 7, gate GT20).

A question offers two or three options (keys A, B, C), one keep-as-is option
(key `keep`), exactly one recommendation, and a cost for every option.
"""

from __future__ import annotations

OPTION_KEYS = ("A", "B", "C")
KEEP = "keep"


def validate(options: list[dict]) -> list[str]:
    """Every rule the options break, as English strings; empty means valid."""
    if not isinstance(options, list):
        return ["options must be a list"]
    errors: list[str] = []
    keys = [o.get("key") for o in options if isinstance(o, dict)]
    if len(keys) != len(options):
        errors.append("every option must be an object")
    choices = [k for k in keys if k in OPTION_KEYS]
    if not 2 <= len(choices) <= 3:
        errors.append(f"needs 2-3 options besides keep, got {len(choices)}")
    if keys.count(KEEP) != 1:
        errors.append(f"needs exactly one keep option, got {keys.count(KEEP)}")
    unknown = [k for k in keys if k not in OPTION_KEYS and k != KEEP]
    if unknown:
        errors.append(f"unknown option keys {unknown}")
    if len(set(keys)) != len(keys):
        errors.append("option keys repeat")
    recommended = [o for o in options if isinstance(o, dict) and o.get("recommended") is True]
    if len(recommended) != 1:
        errors.append(f"needs exactly one recommended option, got {len(recommended)}")
    for option in options:
        if isinstance(option, dict) and not str(option.get("cost", "")).strip():
            errors.append(f"option {option.get('key')!r} has no cost")
        if isinstance(option, dict) and not str(option.get("label", "")).strip():
            errors.append(f"option {option.get('key')!r} has no label")
    return errors


def summary(options: list[dict]) -> dict:
    """The journal's `question` fields for a validated option list."""
    return {
        "options": len(options),
        "has_keep": any(o.get("key") == KEEP for o in options),
        "has_recommendation": any(o.get("recommended") is True for o in options),
    }


def render(question: str, options: list[dict]) -> str:
    """Japanese text of the question for the harness question tool or plain output."""
    lines = [question]
    for option in options:
        mark = "（推奨）" if option.get("recommended") else ""
        label = "今のまま" if option["key"] == KEEP and not option.get("label") else option["label"]
        lines.append(f"- {option['key']}: {label}{mark} 代償: {option['cost']}")
    return "\n".join(lines)
