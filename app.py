"""The entry point that Vercel loads: the same app as `python -m receptionist`, in serve mode."""

from receptionist.vercel import build_app

app = build_app()
