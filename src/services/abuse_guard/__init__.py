"""Key abuse guard: detect an API key sending unusual request volume, alert
the operators, and place a temporary block on the key.

- ``settings``     thresholds and switches, read from the environment
- ``detector``     the rules (pure functions over per-key activity rows)
- ``blocks``       the block lookup used at request time (Redis, DB fallback)
- ``enforcement``  the request gate (HTTP 429 ``key_temporarily_blocked``)
- ``runner``       the scheduled job: detect, block, alert
"""
