"""Defense-in-depth lease checks for VPS consumers.

Monolithic0de remains the authority. These helpers ensure a consumer cannot
accidentally call a protected operation with a stale, wrong-scope or
wrong-revision lease, and provide a single scope for automatic acquire/renew/
release. A missing or invalid lease raises before the protected call.
"""

from __future__ import annotations

import contextlib
from typing import Any, Iterable, Mapping

from .client import LeaseSession, UlpClient, UlpError


class LeaseDenied(UlpError):
    pass


def require_lease(
    lease: Mapping[str, Any],
    scope: str,
    revision: str,
    operations: Iterable[str] = (),
) -> None:
    """Fail closed unless the lease matches the intended protected operation.

    The AS re-checks the delegation, principal, fencing, expiry and revocation
    on every call. This check catches local wiring mistakes before an upstream
    call is attempted.
    """
    if not lease or not lease.get("id"):
        raise LeaseDenied("missing lease")
    if lease.get("scope") != scope:
        raise LeaseDenied(f"lease scope {lease.get('scope')!r} != {scope!r}")
    if lease.get("revision") != revision:
        raise LeaseDenied(f"lease revision {lease.get('revision')!r} != {revision!r}")
    if str(lease.get("state", "active")) != "active":
        raise LeaseDenied(f"lease state is {lease.get('state')!r}")
    ops = set(operations)
    if ops and not ops.issubset(set(lease.get("operations") or [])):
        missing = sorted(ops - set(lease.get("operations") or []))
        raise LeaseDenied(f"lease lacks operations: {missing}")


@contextlib.contextmanager
def protected(
    client: UlpClient,
    scope: str,
    revision: str,
    operations: Iterable[str],
    executing: bool = True,
):
    """Acquire a 600s lease, run the protected block, release it on exit.

    The yielded LeaseSession exposes .lease/.session/.released/.release_error.
    If the block raises, the lease is still released; if release fails, the
    exception is recorded on the session and re-raised after the block so the
    caller cannot claim a clean release.
    """
    with client.lease_session(scope, revision, operations, executing=executing) as ls:
        try:
            yield ls
        except Exception:
            ls.end()
            if ls.release_error:
                raise ls.release_error from None
            raise
        else:
            ls.end()
            if ls.release_error:
                raise ls.release_error


def lease_view(session: LeaseSession) -> dict[str, Any]:
    """Stable, token-free lease metadata for receipts and logs."""
    lease = dict(session.lease)
    lease.pop("access_token", None)
    lease.pop("refresh_token", None)
    return {
        "id": lease.get("id"),
        "fencing": lease.get("fencing"),
        "scope": lease.get("scope"),
        "revision": lease.get("revision"),
        "delegationId": lease.get("delegationId"),
        "state": lease.get("state"),
        "issuedAt": lease.get("issuedAt"),
        "expiresAt": lease.get("expiresAt"),
        "released": session.released,
        "releaseError": str(session.release_error) if session.release_error else None,
    }