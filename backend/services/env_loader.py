"""تحميل ملفات .env مرة واحدة وقبل قراءة أي إعداد.

يُستورد أولاً في database.py وauth.py. سابقاً كان التحميل داخل main.py بعد استيراد
database، فكانت قيمة DATABASE_URL الموجودة في .env تُتجاهل بصمت.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv


def load_env_files() -> None:
    candidates = [os.getenv("FLOWPOS_ENV_FILE", "").strip(), str(Path(__file__).resolve().parent.parent / ".env")]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        candidates.append(os.path.join(meipass, ".env"))
        candidates.append(os.path.join(meipass, "flowpos-sidecar.env"))
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            load_dotenv(candidate, override=False)


load_env_files()
