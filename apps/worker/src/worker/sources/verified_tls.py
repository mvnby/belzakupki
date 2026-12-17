"""Complete the chain omitted by two procurement hosts, keeping public roots."""

from functools import lru_cache
from pathlib import Path
import ssl

import certifi


@lru_cache(maxsize=1)
def procurement_tls() -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=certifi.where())
    # Require a chain to a public root even on Python versions enabling
    # VERIFY_X509_PARTIAL_CHAIN by default.
    context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cafile=str(Path(__file__).with_name("gsgccr46alphasslca2025.pem")))
    return context
