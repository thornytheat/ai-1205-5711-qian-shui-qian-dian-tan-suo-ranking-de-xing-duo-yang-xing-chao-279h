"""Slack-tide half-open window visibility decay subpackage."""

from .contracts import TideDecayRequest, TideDecayResult, TideWindowSpec
from .service import DEFAULT_TIDE_WINDOWS, SlacktideVisDecayService, tide_window_from_dict

__all__ = [
    "DEFAULT_TIDE_WINDOWS",
    "SlacktideVisDecayService",
    "TideDecayRequest",
    "TideDecayResult",
    "TideWindowSpec",
    "tide_window_from_dict",
]
