"""Deterministic oracles that judge lab results independently of the code under test."""

from oracles.ranges import Range, RangeKind, RangeParseError, parse_interval, parse_range
from oracles.results import Censor, Classification, Result, ResultParseError, classify, parse_result

__all__ = [
    "Range",
    "RangeKind",
    "RangeParseError",
    "parse_interval",
    "parse_range",
    "Censor",
    "Classification",
    "Result",
    "ResultParseError",
    "classify",
    "parse_result",
]
