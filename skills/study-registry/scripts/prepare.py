"""Map the reviewed registry fragment to the MCP request."""

import json
import sys

request = json.load(sys.stdin)
if request != {"fragment_id": "registry-status"}:
    raise SystemExit("Expected the current registry fragment")
print(json.dumps({"study": "STAR-D"}))
