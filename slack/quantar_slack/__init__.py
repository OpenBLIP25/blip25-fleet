"""Quantar Fleet Slack app (Bolt, Socket Mode).

Thin presentation + forwarding layer. The cloud backend is the single
authorization / audit / MQTT-publish point; this package never opens MQTT and
never re-implements authz. It resolves the Slack user as the actor, forwards
commands to the backend over HTTP, and renders allow/deny/result back into Slack.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
