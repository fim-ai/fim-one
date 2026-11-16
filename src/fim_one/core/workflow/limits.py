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
# Headers the step sets itself (from the address and the body). An author's
# value for one would contradict what is actually sent.
HTTP_RESERVED_HEADERS: Final = frozenset(
    {"host", "content-length", "transfer-encoding", "connection"}
)
# A value filled in from a variable is masked in the step's error text when
# it is at least this long; shorter ones ("1", "en") are not secrets and
# masking them would leave the text unreadable.
HTTP_MASKED_VALUE_MIN_CHARS: Final = 4

# -- Batch step ---------------------------------------------------------------

# Items one Batch step works through. A longer list fails the step: it is
# not cut short, so nothing is silently left out.
BATCH_MAX_ITEMS: Final = 100
# Items of one Batch step in progress at the same time.
BATCH_MAX_CONCURRENCY: Final = 5
# All the items' outputs together, as JSON. They are kept in the run's
# variables, which a suspended run stores.
BATCH_MAX_OUTPUT_BYTES: Final = 2 * 1024 * 1024  # 2 MB

# A Batch or Loop step ends its own work this long before the step's
# timeout: 5 seconds, or a tenth of the timeout when that is less. It then
# ends with the items it finished, instead of being cut off with nothing.
HELD_STEPS_TIMEOUT_MARGIN_SECONDS: Final = 5.0
HELD_STEPS_TIMEOUT_MARGIN_FRACTION: Final = 0.1

# -- Variable Aggregator step -------------------------------------------------

AGGREGATOR_MAX_SOURCES: Final = 50

# -- Text step ----------------------------------------------------------------

# Text a Text step reads or writes, in characters.
TEXT_MAX_CHARS: Final = 1_000_000
# Parts a split may produce.
TEXT_MAX_PARTS: Final = 10_000

# -- Intent step --------------------------------------------------------------

INTENT_MAX_INTENTS: Final = 20
INTENT_MAX_NAME_CHARS: Final = 100
INTENT_MAX_DESCRIPTION_CHARS: Final = 500
INTENT_MAX_INSTRUCTIONS_CHARS: Final = 2000
# The text to classify, as sent to the model; longer text is cut here.
INTENT_MAX_QUERY_CHARS: Final = 8000

# -- Loop step ----------------------------------------------------------------

# Times one Loop step runs its step, whatever its condition says.
LOOP_MAX_ITERATIONS: Final = 20
LOOP_DEFAULT_ITERATIONS: Final = 5
