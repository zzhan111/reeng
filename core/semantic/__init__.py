"""ReEng semantic pipeline (L1 segmentation, L2 extraction, L3 memory, worker, queries)."""
import os
import sys

# The ingest modules (reeng_fts, reeng_query, ...) are imported by their bare names. They lie in core/ingest, and beside
# this package once deployed.
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.abspath(os.path.join(_HERE, '..', 'ingest')), os.path.abspath(os.path.join(_HERE, '..'))):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)
