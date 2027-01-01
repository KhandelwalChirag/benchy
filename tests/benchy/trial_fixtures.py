"""Test helpers for trial state (not a conftest: that name is ambiguous here)."""

from __future__ import annotations

from benchy.context import AppContext


def exclude_as_infra(context: AppContext, trial_id: str) -> None:
    """Turn a trial into an infrastructure exclusion, the retryable outcome.

    Written with SQL because the store refuses to move a scored trial.
    """
    with context.store._tx() as c:
        c.execute(
            "UPDATE trials SET state='DEAD', verdict=NULL, excluded=1, "
            "failure_class='INFRA_SANDBOX', exclude_reason='INFRA_SANDBOX: fixture' "
            "WHERE trial_id=?",
            (trial_id,),
        )
