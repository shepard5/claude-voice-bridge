#!/bin/zsh
# Start the claude-voice-bridge server (foreground).
cd "$(dirname "$0")"
source "$HOME/.venvs/voice-bridge/bin/activate"
exec python server.py
