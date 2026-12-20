"""Read-only check of the control-plane runtime secret payload.

``infra/gcp/scripts/preflight-gke.sh`` pipes the latest version of the Secret
Manager secret ``rudder-control-plane-runtime`` (a JSON object of ``RUDDER_*``
env vars) into this script on stdin. The script reports, by key name only,
whether every credential the control plane needs on GKE would pass its startup
guards:

* ``RUDDER_AGENT_SHARED_SECRET``, ``RUDDER_ADMIN_PASSWORD`` and
  ``RUDDER_JWT_SECRET`` must not be empty or a shipped placeholder. The rule
  is :data:`rudder_cp.config.UNSAFE_SECRET_VALUES`, the same mapping that
  ``verify_deployment_secrets`` enforces at startup on a public deployment.
* ``RUDDER_SECRET_KEYS`` must be a non-empty, comma-separated list of valid
  Fernet keys. The rule is ``build_fernet``, the same function that
  ``verify_secret_keys`` calls at startup.

It never prints, logs, or raises with a secret value. Each line is
``<KEY>: OK|MISSING|UNSAFE``. Exit status 0 means every key is OK; 1 means at
least one key is MISSING or UNSAFE, or the payload is not a JSON object.
"""

from __future__ import annotations

import json
import sys
from typing import TextIO

from rudder_cp.config import UNSAFE_SECRET_VALUES, is_unsafe_secret_value
from rudder_cp.services.variables import SecretKeyConfigError, build_fernet

SECRET_KEYS = "RUDDER_SECRET_KEYS"
CHECKED_KEYS: tuple[str, ...] = (*UNSAFE_SECRET_VALUES, SECRET_KEYS)

OK = "OK"
MISSING = "MISSING"
UNSAFE = "UNSAFE"


def _secret_keys_status(value: str) -> str:
    keys = tuple(key.strip() for key in value.split(",") if key.strip())
    try:
        build_fernet(keys)
    except SecretKeyConfigError:
        # The exception text describes the rule, not the key, but there is no
        # reason to print it here: the status is enough to act on.
        return UNSAFE
    return OK


def classify(payload: dict[str, object]) -> dict[str, str]:
    """Map each checked key name to OK, MISSING or UNSAFE. Never returns values."""
    statuses: dict[str, str] = {}
    for name in CHECKED_KEYS:
        if name not in payload:
            statuses[name] = MISSING
            continue
        value = payload[name]
        if not isinstance(value, str):
            statuses[name] = UNSAFE
        elif name == SECRET_KEYS:
            statuses[name] = _secret_keys_status(value)
        else:
            statuses[name] = UNSAFE if is_unsafe_secret_value(name, value) else OK
    return statuses


def main(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
    try:
        payload = json.loads(stdin.read())
    except (json.JSONDecodeError, UnicodeDecodeError):
        # Deliberately no exception text: a decode error can quote the input.
        print("runtime secret payload: not valid JSON", file=stdout)
        return 1
    if not isinstance(payload, dict):
        print("runtime secret payload: not a JSON object", file=stdout)
        return 1

    statuses = classify(payload)
    for name, status in statuses.items():
        print(f"{name}: {status}", file=stdout)
    return 0 if all(status == OK for status in statuses.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
