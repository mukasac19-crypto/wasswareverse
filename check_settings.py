"""Describe a settings file without revealing secrets.

    python check_settings.py settings.real.json

Prints only safe facts about the session (its length, its shape, the browser it
names), never the session itself, so the output can be shared.
"""
import json
import re
import sys
from pathlib import Path

from pobot import config
from pobot.po_client import user_agent_for

path = sys.argv[1] if len(sys.argv) > 1 else "settings.json"
raw = json.loads(Path(path).read_text(encoding="utf-8"))["General"]
cfg = config.load(path)
s = cfg.session

print("file:              ", path)
print("account:           ", "REAL" if not cfg.is_demo else "DEMO")
print("server:            ", cfg.url.split("/")[2])
print("uid:               ", cfg.uid, "(number)" if isinstance(raw.get("uid"), int) else "(text)")
print("session length:    ", len(s))
print("still placeholder: ", "PASTE" in s)
print("starts like a real-account session (a:4:{):", s.startswith("a:4:{"))
print("contains session_id / ip_address / user_agent:",
      all(k in s for k in ("session_id", "ip_address", "user_agent")))
ip = re.search(r's:10:"ip_address";s:\d+:"([^"]*)"', s)
print("IP address inside the session:", ip.group(1) if ip else "not found")
print("browser the bot will present:", user_agent_for(cfg))
print("ends with a 32-character code after '}':", bool(re.search(r"\}[0-9a-f]{32}$", s)))
print("leading/trailing spaces:", s != s.strip())
