"""The /velocity-mode-status route was removed (it had no callers and always 500'd).

Velocity mode is observed through the `velocity_mode_active` Prometheus gauge,
the X-Velocity-Mode-* response headers and the velocity_mode_events table.
"""

from src.routes import system


def test_velocity_mode_status_route_is_not_registered():
    paths = {getattr(route, "path", None) for route in system.router.routes}
    assert "/velocity-mode-status" not in paths
