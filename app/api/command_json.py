"""Decode command input before a client or server can collapse repeated fields."""
import json
import math


def _distinct_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _finite(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError
    return value


def decode_command(raw: bytes):
    return json.loads(raw, object_pairs_hook=_distinct_fields, parse_constant=_finite, parse_float=_finite)
