"""Attach caller-supplied, evidence-bound advisory classifications; no I/O."""

import json

MAX_BYTES = 256 * 1024
MAX_CLASSIFICATIONS = 1000
MAX_ID_LENGTH = 256
LABELS = frozenset({"relevant", "irrelevant", "abstain"})


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _constant(_value):
    raise ValueError("non-finite JSON number")


def _records(data):
    if data is None:
        return []
    try:
        if isinstance(data, str):
            if len(data.encode("utf-8")) > MAX_BYTES:
                raise ValueError("classifications exceed byte limit")
            data = json.loads(data, object_pairs_hook=_object, parse_constant=_constant)
        else:
            # Parsed JSON is supported for callers that already own strict decoding.
            encoded = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            if len(encoded.encode("utf-8")) > MAX_BYTES:
                raise ValueError("classifications exceed byte limit")
    except (TypeError, UnicodeError, RecursionError, OverflowError) as exc:
        raise ValueError("invalid classifications JSON") from exc
    if not isinstance(data, list) or len(data) > MAX_CLASSIFICATIONS:
        raise ValueError("classifications must be a bounded JSON array")
    return data


def _key(value):
    return isinstance(value, str) and 0 < len(value) <= MAX_ID_LENGTH


def classify(candidates, classifications):
    """Return copies of identified candidates with optional advisory labels.

    Refuse the entire request if any supplied record is malformed, duplicated,
    unknown or bound to an earlier evidence hash. None opts out.
    """
    records = _records(classifications)
    current = {}
    for candidate in candidates:
        if (not isinstance(candidate, dict) or not _key(candidate.get("id"))
                or not _key(candidate.get("evidenceHash"))
                or "classification" in candidate):
            raise ValueError("expected fresh identified candidates")
        if candidate["id"] in current:
            raise ValueError("duplicate candidate id")
        current[candidate["id"]] = candidate["evidenceHash"]

    labels = {}
    for record in records:
        if not isinstance(record, dict) or set(record) != {"id", "evidenceHash", "label"}:
            raise ValueError("invalid classification record")
        identity, evidence, label = record["id"], record["evidenceHash"], record["label"]
        if not _key(identity) or not _key(evidence) or not isinstance(label, str) or label not in LABELS:
            raise ValueError("invalid classification record")
        if identity in labels:
            raise ValueError("duplicate classification id")
        if identity not in current or current[identity] != evidence:
            raise ValueError("unknown or stale classification evidence")
        labels[identity] = label

    return [{**candidate, **({"classification": labels[candidate["id"]]}
                            if candidate["id"] in labels else {})}
            for candidate in candidates]
