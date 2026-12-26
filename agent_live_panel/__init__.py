"""Persistent, protocol-driven multi-source live agent panel."""
from .protocol import PROTOCOL, PanelProtocolError, validate_event

__all__ = ["PROTOCOL", "PanelProtocolError", "validate_event"]
