"""Entry point: ``python main.py`` (equivalent to ``uvicorn app.main:app``)."""
from __future__ import annotations

import uvicorn

from app.config import get_settings

if __name__ == "__main__":
    s = get_settings()
    uvicorn.run("app.main:app", host=s.host, port=s.port, log_level=s.log_level.lower(), ws_ping_interval=20)
