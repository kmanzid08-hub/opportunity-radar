"""Workspace-only learning from explicit pursuit feedback.

No company-private feedback goes to public discovery, other tenants, or an
external AI provider. This is a small ranking preference, never a match score.
"""
from collections import defaultdict
from datetime import datetime, timezone, timedelta

from sqlalchemy import select
from app.beta_scope import principal
from app.beta_models import WorkspaceOpportunity
from app.models import Opportunity

POSITIVE = frozenset({"Interested", "Preparing proposal", "Applied"})
NEGATIVE = frozenset({"Not relevant", "Not eligible", "Rejected"})


def feedback_weights(rows):
    counts = defaultdict(lambda: [0, 0])
    for category, status in rows:
        if status in POSITIVE:
            counts[category][0] += 1
        elif status in NEGATIVE:
            counts[category][1] += 1
    # Shrink sparse feedback; a single click cannot dominate recommendations.
    return {category: 5 * (positive - negative) / (positive + negative + 4)
            for category, (positive, negative) in counts.items()}


def workspace_feedback_weights(db):
    user = principal.get()
    if user is None:
        return {}
    rows = db.execute(select(Opportunity.category, WorkspaceOpportunity.status)
        .join(WorkspaceOpportunity, WorkspaceOpportunity.opportunity_id == Opportunity.id)
        .where(WorkspaceOpportunity.workspace_id == user.workspace_id,
               WorkspaceOpportunity.updated_at >= datetime.now(timezone.utc) - timedelta(days=90),
               WorkspaceOpportunity.status.in_(POSITIVE | NEGATIVE))
        .order_by(WorkspaceOpportunity.updated_at.desc()).limit(500)).all()
    return feedback_weights(rows)


def ranking_adjustment(weights, category, status):
    # The user's own dismissal takes precedence over learned category ranking.
    if status in NEGATIVE or status == "Already aware":
        return -5
    if status in POSITIVE:
        return 5
    return weights.get(category, 0)
