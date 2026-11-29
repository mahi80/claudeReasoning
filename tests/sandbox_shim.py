"""Stand-in for an operator sandbox in tests: records the command, then runs it unchanged."""
import json
import subprocess
import sys

with open(sys.argv[1], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[2:]) + "\n")
sys.exit(subprocess.call(sys.argv[2:]))
