"""Fail-closed staged-profit execution flag policy."""


def should_run_staged_profit_executor(
    *, enabled: bool, armed: bool, pending_intent: bool
) -> bool:
    """Run the executor only when armed, except to reconcile a durable pending intent."""
    return pending_intent is True or (enabled is True and armed is True)
