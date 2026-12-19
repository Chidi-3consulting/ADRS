"""Which audit-log entries a person may read.

The log is one chain per group, so its rows carry no company. Someone whose roles are all held
for particular companies or departments reads only entries about things they can see there:
records, categories and RoPA entries. Group-level roles read the whole log."""

from sqlalchemy import and_, false, or_, select

from app.core.context import Ctx
from app.models import AuditLog, DataCategory, DataRecord, RopaEntry


def scoped(query, ctx: Ctx):
    if ctx.sees_whole_group:
        return query
    entities = sorted(ctx.full_entity_ids or ())
    units = sorted(ctx.unit_ids)
    visible = sorted(set(entities) | {ctx.unit_entity[u] for u in units if u in ctx.unit_entity})
    if not entities and not units:
        return query.filter(false())

    def subject(kind, ids):
        return and_(AuditLog.entity_type == kind, AuditLog.entity_id.in_(ids))

    records = select(DataRecord.id).where(
        DataRecord.organization_id == ctx.org_id,
        or_(DataRecord.entity_id.in_(entities), DataRecord.unit_id.in_(units)),
    )
    categories = select(DataCategory.id).where(
        DataCategory.organization_id == ctx.org_id, DataCategory.entity_id.in_(visible)
    )
    ropa = select(RopaEntry.id).where(RopaEntry.organization_id == ctx.org_id, RopaEntry.entity_id.in_(visible))
    return query.filter(
        or_(subject("data_record", records), subject("data_category", categories), subject("ropa_entry", ropa))
    )
