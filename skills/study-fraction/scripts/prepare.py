"""Supply the fixed fictional observation counts for the demonstration."""

import json
import sys

request = json.load(sys.stdin)
if request != {"fragment_id": "article-fraction"}:
    raise SystemExit("Expected the educational calculation fragment")
print(json.dumps({"successes": 18, "observations": 60}))
