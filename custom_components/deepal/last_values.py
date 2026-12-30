"""Values kept across a Home Assistant restart.

A sleeping car's first report can lack readings it sent before, which would
show as unknown until it wakes. The slow-changing ones are saved and fill the
gaps after a restart, each only until the car reports it again. Live states
(doors, windows, locks, lamps, charging, plug, speed, power, location) are not
saved, since an old one would mislead.

Idea from manuelem1984/dec_deepal (MIT).
"""

from __future__ import annotations

from typing import Any

#: Condition paths to keep. "*" stands for each seat or wheel.
KEPT: tuple[tuple[str, ...], ...] = (
    ("vehicleStatus", "soc"),
    ("vehicleStatus", "drvMileage"),
    ("vehicleStatus", "totalMileage"),
    ("vehicleStatus", "steeringWheelHeater"),
    ("vehicleStatus", "airBagSysStatus"),
    ("vehicleStatus", "absAntiLockBrakingSysStatus"),
    ("vehicleStatus", "powerSteeringSysStatus"),
    ("hvac", "acStatus"),
    ("hvac", "remoteTemp"),
    ("hvac", "defrostStatus"),
    ("hvac", "insideTemp"),
    ("hvac", "outsideTemp"),
    ("hvac", "insideHumidity"),
    ("hvac", "insideHumidityRaw"),
    ("charge", "maxSocPercent"),
    ("charge", "chargePlanList"),
    ("fuel", "levelPercent"),
    ("fuel", "volumeL"),
    ("fuel", "remainingRangeKm"),
    ("tire", "*", "pressure"),
    ("tire", "*", "warning"),
    ("seat", "*", "level"),
    ("seat", "*", "heatStatus"),
    ("seat", "*", "ventStatus"),
    ("warningLights", "*"),
)


def _get(condition: Any, path: tuple[str, ...]) -> Any:
    for key in path:
        if not isinstance(condition, dict):
            return None
        condition = condition.get(key)
    return condition


def _reading(condition: dict[str, Any], path: tuple[str, ...]) -> Any:
    """The value at a path, or None for no reading (a parked S07 sends -1 for seats)."""
    value = _get(condition, path)
    if path[0] == "seat" and isinstance(value, int) and value < 0:
        return None
    return value


def readings(condition: dict[str, Any]) -> dict[str, Any]:
    """The kept values a condition has, keyed by dotted path."""
    found: dict[str, Any] = {}
    for path in KEPT:
        if "*" not in path:
            paths = [path]
        else:
            star = path.index("*")
            parent = _get(condition, path[:star])
            names = parent if isinstance(parent, dict) else ()
            paths = [(*path[:star], name, *path[star + 1 :]) for name in names]
        for concrete in paths:
            value = _reading(condition, concrete)
            if value is not None:
                found[".".join(concrete)] = value
    return found


def fill(condition: dict[str, Any], restored: dict[str, Any]) -> dict[str, Any]:
    """Return the condition with its missing readings taken from the restored ones.

    A value the car now reports is dropped from ``restored``, so it never
    comes back afterwards.
    """
    for dotted in list(restored):
        path = tuple(dotted.split("."))
        # The S05's 87.5 C "no reading", saved by an earlier version.
        if path == ("hvac", "insideTemp") and restored[dotted] == 875:
            del restored[dotted]
            continue
        if _reading(condition, path) is not None:
            del restored[dotted]
            continue
        # Copy each level on the way down: the caller's dicts stay as they were.
        condition = dict(condition)
        level = condition
        for key in path[:-1]:
            child = level.get(key)
            level[key] = dict(child) if isinstance(child, dict) else {}
            level = level[key]
        level[path[-1]] = restored[dotted]
    return condition
