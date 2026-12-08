"""Confirm a fresh instance after the owner replaces both containers."""
import time
from probe_logical_state import digest, emit, observe


def verify_empty(read):
    for index in range(2):
        if index:
            time.sleep(0.25)
        counts = read()
        if any(counts.values()):
            raise ValueError("instance_not_empty")
        result = digest(counts)
    return result


if __name__ == "__main__":
    raise SystemExit(emit(lambda: verify_empty(observe)))
