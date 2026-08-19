"""qrenderdoc extension entry point for the RenderDoc MCP bridge.

This package must remain compatible with RenderDoc's embedded Python 3.6.
"""

from .bridge import BridgeExtension

_bridge = None


def register(version, ctx):
    global _bridge
    if _bridge is not None:
        _bridge.stop()
    _bridge = BridgeExtension(version, ctx)
    _bridge.start()


def unregister():
    global _bridge
    if _bridge is not None:
        _bridge.stop()
        _bridge = None
