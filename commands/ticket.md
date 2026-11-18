---
description: Set the ticket for this session, or show its budget status
argument-hint: "[TICKET-ID | status]"
allowed-tools: Bash(sh:*)
---
The ticket-tracker hook normally handles this command before it reaches you. If you are reading this, run:

- With an argument (`$ARGUMENTS`): `sh "${CLAUDE_PLUGIN_ROOT}/scripts/run.sh" set-ticket "$ARGUMENTS" --agent claude`
- Without one: `sh "${CLAUDE_PLUGIN_ROOT}/scripts/run.sh" status`

Show the output to the user verbatim and do nothing else.
