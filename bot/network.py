"""Bounded retry delays shared by the network clients; no retried POSTs here."""
from __future__ import annotations
import random
import math
import time
from email.utils import parsedate_to_datetime

# Release v1.0 (BUG-101): the longest pause a Retry-After header may ask for. A server that names ten years
# (or a date far ahead) made Steam wait that long, also across restarts (the pause is saved).
RETRY_AFTER_CAP = 3600.0

def retry_after(value, cap=RETRY_AFTER_CAP):
    if not value: return 0.0
    try:
        seconds=float(value)
        return min(cap,max(0.,seconds)) if math.isfinite(seconds) else 0.
    except (ValueError,TypeError):
        try: return min(cap,max(0.,parsedate_to_datetime(value).timestamp()-time.time()))
        except (ValueError,TypeError,OverflowError): return 0.

def backoff(attempt,base=15,cap=1800):
    return min(cap,base*2**min(max(0,attempt-1),12)*random.uniform(0.8,1.2))
