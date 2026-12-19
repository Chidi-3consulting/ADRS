"""Automatic group and scope filtering for every ORM query on a signed-in request.

``tenant_context`` (app/core/context.py) puts the signed-in group and scopes into
``db.info``; from then on every SELECT, and every bulk UPDATE or DELETE, through that database
session is limited to the group, and the governed tables to the person's entities and units. Background jobs, the platform
console and sign-in never set it, so they are unaffected. A deliberate cross-group query says
so with ``.execution_options(skip_tenant_filter=True)``."""

from sqlalchemy import event, or_
from sqlalchemy.orm import Session, with_loader_criteria

import app.models as _models  # noqa: F401  (all mappers registered before we list them)
from app.database import Base

# users.organization_id is a person's home group only; access comes from memberships, so a
# consultant who belongs to two groups must stay visible in both.
UNFILTERED_TABLES = {"users"}

TENANT_MODELS = sorted(
    (
        m.class_
        for m in Base.registry.mappers
        if "organization_id" in m.columns and m.class_.__tablename__ not in UNFILTERED_TABLES
    ),
    key=lambda c: c.__tablename__,
)

ENTITY_SCOPED_MODELS = [
    _models.ConsentReceipt,
    _models.DataCategory,
    _models.DataRecord,
    _models.RopaEntry,
]

TENANT_KEYS = ("tenant_org_id", "tenant_entities", "tenant_units", "tenant_unit_entities")


def clear(db) -> None:
    for k in TENANT_KEYS:
        db.info.pop(k, None)


@event.listens_for(Session, "do_orm_execute")
def _apply_tenant_filter(state):
    # Bulk UPDATE and DELETE (query.update(), query.delete(), session.execute(update(...)))
    # are limited exactly like SELECT, so a signed-in request can never change or remove
    # another group's rows by a statement that forgot its organization_id filter.
    if not (state.is_select or state.is_update or state.is_delete):
        return
    if state.execution_options.get("skip_tenant_filter"):
        return
    org_id = state.session.info.get("tenant_org_id")
    if org_id is None:
        return
    opts = [
        with_loader_criteria(cls, lambda c: c.organization_id == org_id, include_aliases=True) for cls in TENANT_MODELS
    ]
    entity_set = state.session.info.get("tenant_entities")  # None = every entity in the group
    if entity_set is not None:
        # lists, not sets: closure values become (expanding) bound parameters
        entities = sorted(entity_set)
        units = sorted(state.session.info.get("tenant_units") or ())
        visible = sorted(set(entity_set) | set(state.session.info.get("tenant_unit_entities") or ()))
        for cls in ENTITY_SCOPED_MODELS:
            if cls is _models.DataRecord:
                opts.append(
                    with_loader_criteria(
                        cls, lambda c: or_(c.entity_id.in_(entities), c.unit_id.in_(units)), include_aliases=True
                    )
                )
            else:
                opts.append(with_loader_criteria(cls, lambda c: c.entity_id.in_(visible), include_aliases=True))
    state.statement = state.statement.options(*opts)
