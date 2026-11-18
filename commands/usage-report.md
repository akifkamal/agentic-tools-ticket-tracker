---
description: Report token usage, cost and budget per ticket and model
argument-hint: "[TICKET-ID]"
allowed-tools: Bash(sh:*)
---
!`sh "${CLAUDE_PLUGIN_ROOT}/scripts/run.sh" report $ARGUMENTS`

Show the report above to the user as a compact table (ticket, budget, used %, cost, input/output tokens, models).
Don't add commentary beyond one line pointing out any ticket at or over 90% of its budget.
