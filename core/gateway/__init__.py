"""ReEng gateway (MCP server, realtime API)."""
import os
import sys

# As in `semantic`, plus the sensor adapters: adapters/ in the repo, beside this package once deployed.
_CORE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_CORE, *(os.path.join(_CORE, *_d) for _d in (('ingest',), ('adapters',), ('..', 'adapters')))):
    if os.path.isdir(_p) and os.path.abspath(_p) not in sys.path:
        sys.path.insert(0, os.path.abspath(_p))
