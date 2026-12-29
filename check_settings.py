"""Describe a settings file without revealing secrets.

    python check_settings.py settings.json

Prints only safe facts about the session (its length and shape), never the
session itself, the account id, or any IP address.
"""
import json
import re
import sys
from pathlib import Path

from pobot import config
from pobot.po_client import user_agent_for

path = sys.argv[1] if len(sys.argv) > 1 else "settings.json"
if not Path(path).exists():
    raise SystemExit(f"{path} is missing. Copy settings.example.json to settings.json first.")
raw = json.loads(Path(path).read_text(encoding="utf-8"))["General"]
cfg = config.load(path)
s = cfg.session

print("file:              ", path)
print("account:           ", "REAL" if not cfg.is_demo else "DEMO")
print("server:            ", cfg.url.split("/")[2])
print("uid set:           ", bool(cfg.uid), "(number)" if isinstance(raw.get("uid"), int) else "(text)")
print("session length:    ", len(s))
print("still placeholder: ", "PASTE" in s)
print("starts like a real-account session (a:4:{):", s.startswith("a:4:{"))
print("contains session_id / ip_address / user_agent:",
      all(k in s for k in ("session_id", "ip_address", "user_agent")))
print("browser the bot will present:", user_agent_for(cfg)[:40] + "...")
print("ends with a 32-character code after '}':", bool(re.search(r"\}[0-9a-f]{32}$", s)))
print("leading/trailing spaces:", s != s.strip())
print("signal feed:       ", cfg.signal_feed)
print("volatility source: ", cfg.volatility_source)
print("IQ Option ssid set:", bool(cfg.iq_ssid))
