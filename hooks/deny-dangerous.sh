#!/bin/bash
# Global agent command guard.
# Blocks catastrophic shell commands before agents run them.
# Denylist: ~/.agents/hooks/dangerous-patterns.txt (one ERE regex per line).
#
# Used by:
#   Claude Code  ~/.claude/settings.json  PreToolUse (matcher Bash)
#   Codex        ~/.codex/hooks.json      PreToolUse (matcher Bash)
#   Cursor       ~/.cursor/hooks.json     beforeShellExecution (arg: cursor)
#
# stdin:  hook JSON. Claude/Codex put the command at .tool_input.command,
#         Cursor at .command.
# Block:  default mode -> exit 2 + reason on stderr (Claude/Codex contract).
#         "cursor" mode -> {"permission":"deny",...} JSON on stdout, exit 0.
# Allow:  default mode -> exit 0, silent. cursor mode -> {"permission":"allow"}.

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PATTERNS_FILE="${HW_DANGEROUS_PATTERNS_FILE:-$SCRIPT_DIR/dangerous-patterns.txt}"
if [ -z "${HW_DANGEROUS_PATTERNS_FILE:-}" ] && [ ! -f "$PATTERNS_FILE" ]; then
  PATTERNS_FILE="$HOME/.agents/hooks/dangerous-patterns.txt"
fi
MODE="${1:-exitcode}"

allow() {
  [ "$MODE" = "cursor" ] && printf '{"permission":"allow"}\n'
  [ "$MODE" = "antigravity" ] && printf '{"decision":"allow"}\n'
  exit 0
}

# Without jq we cannot inspect the command: fail open rather than break agents.
command -v jq >/dev/null 2>&1 || allow

INPUT=$(cat)
if ! printf '%s' "$INPUT" | jq -e . >/dev/null 2>&1; then
  if [ "$MODE" = "antigravity" ] || [ "${HW_HOOK_FORMAT:-}" = "antigravity" ]; then
    printf '{"decision":"deny","reason":"Invalid hook JSON"}\n'; exit 0
  fi
  allow
fi
if [ "${HW_HOOK_FORMAT:-}" = "antigravity" ] || printf '%s' "$INPUT" | jq -e 'has("toolCall")' >/dev/null 2>&1; then
  MODE=antigravity
fi
if [ "$MODE" = "antigravity" ] && ! printf '%s' "$INPUT" | jq -e '(.toolCall | type == "object") and (.toolCall.name | type == "string" and length > 0)' >/dev/null 2>&1; then
  printf '{"decision":"deny","reason":"Missing or invalid toolCall name"}\n'; exit 0
fi
if [ "$MODE" = "antigravity" ]; then
  TOOL=$(printf '%s' "$INPUT" | jq -r '.toolCall.name // empty')
else
  TOOL=$(printf '%s' "$INPUT" | jq -r '.tool_name // .toolName // .toolCall.name // empty')
fi
case "$TOOL" in
  apply_patch|Write|Edit|MultiEdit|NotebookEdit|Read|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content) allow ;;
esac
if [ "$MODE" = "antigravity" ] && printf '%s' "$INPUT" | jq -e 'has("toolCall")' >/dev/null 2>&1; then
  case "${TOOL##*.}" in
    run_command|bash|exec_command|shell|local_shell|command_execution|terminal)
      if ! printf '%s' "$INPUT" | jq -e '.toolCall.args.CommandLine | type == "string" and (length > 0)' >/dev/null 2>&1; then
        printf '{"decision":"deny","reason":"Missing or invalid CommandLine"}\n'; exit 0
      fi ;;
  esac
fi
# .tool_input = Claude/Codex, .toolInput = Grok CLI, .toolCall = AGY
if [ "$MODE" = "antigravity" ]; then
  CMD=$(printf '%s' "$INPUT" | jq -r '.toolCall.args.CommandLine // empty' 2>/dev/null)
else
  CMD=$(printf '%s' "$INPUT" | jq -r '.tool_input.command // .tool_input.cmd // .toolCall.args.CommandLine // .toolInput.command // .command // .tool_input.CommandLine // .toolInput.CommandLine // .CommandLine // empty' 2>/dev/null)
fi

[ -z "$CMD" ] && allow
[ -f "$PATTERNS_FILE" ] || allow

# printf/echo argument text is DATA, not code. A report that *mentions* a
# dangerous command (18.08: printf of a finding was blocked) must not trip the
# guard — but stripping quoted text anywhere would let real commands hide
# behind quotes. Compromise: a printf/echo segment (chars between ; | &) is
# removed from the matched copy ONLY when it provably executes and writes
# nothing — no $ (expansion/command substitution), no backtick, no > redirect.
# Separators stay in place and everything else is byte-identical, so patterns
# spanning ;|& (pipe-to-shell, fork bomb) keep matching. A false block is
# recoverable, a missed block is not.
re_data_cmd='^[[:space:]]*(printf|echo)([[:space:]]|$)'
re_expand='[$`>]'
MATCH_CMD=""
_rest="$CMD"
_nl=$'\n'
while [[ -n "$_rest" ]]; do
  if [[ "$_rest" =~ ^([^;&|${_nl}]*)([;&|${_nl}])(.*)$ ]]; then
    _seg="${BASH_REMATCH[1]}"; _sep="${BASH_REMATCH[2]}"; _rest="${BASH_REMATCH[3]}"
  else
    _seg="$_rest"; _sep=""; _rest=""
  fi
  if [[ ! ( "$_seg" =~ $re_data_cmd && ! "$_seg" =~ $re_expand ) ]]; then
    MATCH_CMD+="$_seg"
  fi
  MATCH_CMD+="$_sep"
done

while IFS= read -r pattern; do
  case "$pattern" in ''|\#*) continue ;; esac
  if printf '%s\n' "$MATCH_CMD" | grep -qE -- "$pattern" 2>/dev/null; then
    if [ "$MODE" = "antigravity" ]; then
      jq -cn --arg p "$pattern" '{decision:"deny", reason:("Command guard blocked a dangerous command. Matched pattern: " + $p + ". Do not retry or work around the guard.")}'
      exit 0
    fi
    if [ "$MODE" = "cursor" ]; then
      jq -cn --arg p "$pattern" '{
        permission: "deny",
        user_message: "Command guard blocked a dangerous command.",
        agent_message: ("This command was blocked by the global dangerous-command guard (~/.agents/hooks/dangerous-patterns.txt). Matched pattern: " + $p + ". Do not retry it or try to work around the guard; explain the block to the user instead.")
      }'
      exit 0
    fi
    echo "Blocked by the global dangerous-command guard (~/.agents/hooks/dangerous-patterns.txt). Matched pattern: $pattern. Do not retry it or try to work around the guard; explain the block to the user instead." >&2
    exit 2
  fi
done < "$PATTERNS_FILE"

allow
