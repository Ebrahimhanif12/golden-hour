"""Console logging, in UTF-8 and without phone numbers."""
import logging
import sys

from app.privacy import PhoneMaskingFormatter


def setup_logging() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles can't print Bangla
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(PhoneMaskingFormatter("%(asctime)s %(levelname)-7s %(name)-9s %(message)s", "%H:%M:%S"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    for noisy in ("httpx", "httpx2", "openai", "pypdf"):
        logging.getLogger(noisy).setLevel(logging.ERROR)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
