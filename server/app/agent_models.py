"""Agent model ids (stage 6), pure: one normalized id per model however an agent spells it, in Python and as a SQL
expression that gives the same results (tested), so queries can group usage by it."""
from __future__ import annotations

import re

WHITESPACE = " \t\r\n"
DATE_SUFFIX = re.compile(r"-[0-9]{8}\Z")


def normalize_model(model: str | None) -> str | None:
    """Lowercased, without a `provider/` prefix (everything up to the last `/`) or a trailing `-YYYYMMDD` date:
    `anthropic/claude-opus-4-5-20251101` → `claude-opus-4-5`. None when nothing is left."""
    if model is None:
        return None
    value = model.strip(WHITESPACE).lower().rsplit("/", 1)[-1]
    return DATE_SUFFIX.sub("", value) or None


def sql(column: str) -> str:
    """`normalize_model` as a SQL expression over `column` (NULL when nothing is left)."""
    return (f"NULLIF(regexp_replace(regexp_replace(lower(btrim({column}, E' \\t\\r\\n')), '^.*/', ''), "
            f"'-[0-9]{{8}}$', ''), '')")
