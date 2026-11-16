"""Hard limits of workflow steps.

Shared by the blueprint schema (what may be saved) and the executors (what
runs), so the two cannot drift apart.
"""

from __future__ import annotations

from typing import Final

# -- HTTP Request step --------------------------------------------------------

HTTP_DEFAULT_TIMEOUT_SECONDS: Final = 30.0
HTTP_MAX_TIMEOUT_SECONDS: Final = 120.0
HTTP_DEFAULT_RESPONSE_BYTES: Final = 1024 * 1024  # 1 MB
HTTP_MAX_RESPONSE_BYTES: Final = 5 * 1024 * 1024  # 5 MB
HTTP_MAX_REQUEST_BODY_BYTES: Final = 1024 * 1024  # 1 MB, after variables are filled in
HTTP_MAX_REDIRECTS: Final = 5
HTTP_MAX_HEADERS: Final = 50
