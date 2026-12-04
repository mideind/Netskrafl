"""

    Settings of the guest host in the Explo app

    Copyright © 2026 Miðeind ehf.
    Author: Vilhjálmur Þorsteinsson

    The Creative Commons Attribution-NonCommercial 4.0
    International Public License (CC-BY-NC 4.0) applies to this software.
    For further information, see https://github.com/mideind/Netskrafl


    A guest (anonymous user) of the Explo app is met on its Home screen by
    a robot host, which offers games by a few timing rules: how many wins
    move the guest up to the next robot, how often a game against a person
    is offered, and so on. The app has these numbers built in.

    This module validates a set of replacements for them. The set is stored
    as the guest_host field of the client configuration record (see
    appversion.py) and handed to the apps via /inituser, so that the numbers
    can be adjusted without an app release.

    The app checks each number against the same limits, and keeps its
    built-in default for one that is missing or outside them. The checks
    here are for the operator: a mistake is refused when the record is
    written, instead of being silently ignored by the apps.

"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Tuple, cast

import re

from db.protocols import GuestHostDict


# The numbers, each with its lowest and highest allowed value. These
# mirror the limits in the app (src/logic/guestHostSettings.ts in its
# repository): change them in both places.
NUMBER_LIMITS: Mapping[str, Tuple[int, int]] = {
    "wins_to_move_up": (1, 10),
    "paid_dare_every_visits": (1, 50),
    "doors_every_visits": (1, 50),
    "doors_later_after_games": (1, 100),
    "doors_every_visits_later": (1, 50),
    "sign_in_abandons_for_rare": (1, 20),
    "doors_every_visits_rare": (1, 100),
    "long_absence_days": (1, 60),
    "heavy_loss_margin": (20, 500),
}

# A label is short and plain, as it becomes a property of analytics events
_LABEL_RE = re.compile(r"[A-Za-z0-9_.-]{1,24}")

# Labels that the app uses itself: for its built-in numbers, and for
# numbers from the server that carry no label
RESERVED_LABELS = frozenset(("default", "remote"))


def validate_guest_host(val: Any) -> Tuple[Optional[GuestHostDict], str]:
    """Validate a candidate set of guest host settings, returning
    (settings, "") if valid, or (None, error_message) otherwise.
    Every number is optional, but a set that has numbers must have a
    label, so that what the apps measure can be told apart by the
    numbers that were in effect. An empty set is valid."""
    if not isinstance(val, dict):
        return None, "Field guest_host must be an object"
    d = GuestHostDict()
    for key, v in cast(Dict[Any, Any], val).items():
        if key == "label":
            if not isinstance(v, str) or not _LABEL_RE.fullmatch(v):
                return None, (
                    "Field guest_host.label must be 1-24 characters: "
                    "letters, digits, underscore, period or hyphen"
                )
            if v in RESERVED_LABELS:
                return None, f"Field guest_host.label may not be '{v}'"
            d["label"] = v
        elif key in NUMBER_LIMITS:
            lo, hi = NUMBER_LIMITS[key]
            # A bool is an int in Python, but not a number here
            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                return None, (
                    f"Field guest_host.{key} must be a whole number "
                    f"from {lo} to {hi}"
                )
            d[key] = v  # type: ignore[literal-required]
        else:
            return None, f"Unknown field: guest_host.{key}"
    if len(d) > 0 and "label" not in d:
        return None, "Field guest_host.label is required with the numbers"
    return d, ""
