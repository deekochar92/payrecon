"""Vercel entry point (FastAPI preset): the stateless demo app, roadmap 3.5.

Vercel's FastAPI preset looks for `app` in main.py at the project root, installs requirements.txt and runs
the app as one function in the region set in vercel.json. Nothing here is used by the local CLI.
"""
import os

os.environ.setdefault("PAYRECON_DEMO", "1")

from payrecon.web.demo import create_demo_app  # noqa: E402

app = create_demo_app()
