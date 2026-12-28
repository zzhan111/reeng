"""Omarchy Hyprland IPC window sensor adapter."""
from .hyprland_sensor import (
    ADAPTER_NAME,
    HyprlandSpanCollector,
    ingest_sensor_spans,
    sanitize_hyprland_window,
)

__all__ = [
    'ADAPTER_NAME',
    'HyprlandSpanCollector',
    'ingest_sensor_spans',
    'sanitize_hyprland_window',
]
