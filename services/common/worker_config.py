"""Settings every Redis-connected worker needs (environment / ``.env`` only)."""
import os

from dotenv import load_dotenv

load_dotenv()


class Config:
    """Worker configuration. Raises at import if ``ENCRYPTION_KEY`` is missing or too short."""

    # Redis (the MRS broker's job and result queues)
    REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
    REDIS_PORT = int(os.environ.get("REDIS_PORT", 6379))
    REDIS_DB = int(os.environ.get("REDIS_DB", 0))
    REDIS_PASSWORD = os.environ.get("REDIS_PASSWORD")
    REDIS_SSL = os.environ.get("REDIS_SSL", "false").lower() == "true"
    REDIS_JOB_RESULTS_QUEUE = "queue:job_results"

    # Shared secret for manager <-> worker payloads
    ENCRYPTION_KEY = os.environ.get("ENCRYPTION_KEY")
    if not ENCRYPTION_KEY:
        raise ValueError("ENCRYPTION_KEY must be set in the .env file or the environment.")
    if len(ENCRYPTION_KEY) < 32:
        raise ValueError("ENCRYPTION_KEY must be at least 32 characters for security.")

    WORKER_HEARTBEAT_INTERVAL = int(os.environ.get("WORKER_HEARTBEAT_INTERVAL", 30))
