"""SSE frame parser shared by the Streamlit client and its tests."""

import json


def parse_sse(lines):
    """Yield (event_kind, payload) pairs; ignore comments and blank lines."""
    kind = ""
    for line in lines:
        if line.startswith("event: "):
            kind = line[7:].strip()
        elif line.startswith("data: "):
            yield kind, json.loads(line[6:])
