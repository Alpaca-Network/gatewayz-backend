"""Spend guard: provider-side spend reconciliation and unbacked-usage alerts.

- ``provider_costs``: provider cost-API fetchers and the provider registry.
- ``detectors``: pure logic that turns fetched numbers into findings.
- ``alerts``: delivery (email, structured log, Sentry), dedupe, auto-suspend.
- ``runner``: the scheduled job that ties them together.

See docs/SPEND_GUARD.md.
"""
