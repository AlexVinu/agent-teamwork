#!/bin/sh
set -eu
cd "$(dirname "$0")"
target=$(/usr/bin/osascript <<'APPLESCRIPT'
set choices to {"Codex", "Claude Code", "Gemini CLI", "Только панель и MCP"}
set picked to choose from list choices with title "Agent Teamwork" with prompt "Выберите клиент. Для других клиентов повторите установку." default items {"Codex"} OK button name "Установить" cancel button name "Отмена"
if picked is false then return "cancel"
return item 1 of picked
APPLESCRIPT
)
case "$target" in
  Codex) exec ./pair install codex ;;
  "Claude Code") exec ./pair install claude ;;
  "Gemini CLI") exec ./pair install gemini ;;
  "Только панель и MCP") exec ./pair install runtime ;;
  cancel) exit 0 ;;
  *) exit 1 ;;
esac
