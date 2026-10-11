"""ASGI entry point for the hosted app: `uvicorn payrecon.hosted.entry:app`. Reads DATABASE_URL and PAYRECON_SECRET."""
from .app import create_hosted_app

app = create_hosted_app(scheduler=True, worker=True)
