from __future__ import annotations

import json
from decimal import Context, Decimal, MAX_EMAX, MIN_EMIN


def parse_precise_float(text: str):
    number, exact = float(text), Decimal(text)
    if not exact.is_finite():
        raise ValueError("nonfinite_json_number")
    if Decimal(str(number)) == exact:
        return number
    return exact.normalize(Context(prec=len(text), Emin=MIN_EMIN, Emax=MAX_EMAX))


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate_json_member")
    return result


def canonical_json(value, *, sort_keys: bool = True) -> str:
    try:
        return json.dumps(value, sort_keys=sort_keys, ensure_ascii=False, separators=(",", ":"))
    except TypeError:
        # Only lossless numeric literals take this path. Keep numbers distinct from strings.
        if isinstance(value, Decimal):
            return str(value) if value.as_tuple().exponent else str(value) + ".0"
        if isinstance(value, (list, tuple)):
            return "[" + ",".join(canonical_json(v, sort_keys=sort_keys) for v in value) + "]"
        if isinstance(value, dict):
            keys = sorted(value) if sort_keys else value
            return "{" + ",".join(canonical_json(k) + ":" + canonical_json(value[k], sort_keys=sort_keys) for k in keys) + "}"
        raise
