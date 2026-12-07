"""Demo mode (``DEMO_MODE=1``): a self-contained showcase with simulated data.

Everything a visitor can click works, but nothing leaves the box:

* downloads are simulated (realistic sizes, speeds, files, pause / resume /
  cancel, failures) and land as sparse placeholder files in the library;
* deployments are simulated (image pull, model load, health, delivery info,
  chat test, logs) without Docker or GPUs;
* engine health, the Ollama model list and webhook tests answer locally;
* signing out never rotates the shared session key (other visitors stay in).

The database and model directory are reset on every start, so a scheduled
``docker compose restart`` gives each day a fresh demo.
"""

from app.config import get_settings


def enabled() -> bool:
    return bool(get_settings().demo_mode)
