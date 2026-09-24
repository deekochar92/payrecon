"""Vercel entry point: the stateless demo app (roadmap 3.5). See vercel.json."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # the repo root, so `payrecon` imports
os.environ.setdefault("PAYRECON_DEMO", "1")

from payrecon.web.demo import create_demo_app  # noqa: E402

app = create_demo_app()
