"""JSON helpers: browsers reject NaN/Infinity, so replace them with null."""
from __future__ import annotations

import math
from typing import Any


def clean(o: Any) -> Any:
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    try:
        import numpy as np

        if isinstance(o, np.generic):
            return clean(o.item())
    except Exception:  # pragma: no cover
        pass
    return o
