"""Entities and units inside a group."""
from sqlalchemy.orm import Session

from app.models import Entity, EntityDomain, Organization


def create_default_entity(db: Session, org: Organization) -> Entity:
    """Every group starts with one entity carrying its country, plus a pending claim on its domain."""
    ent = Entity(organization_id=org.id, name=org.name, country=(org.country or "NG"), timezone="UTC")
    db.add(ent)
    db.flush()
    if org.primary_domain:
        db.add(EntityDomain(organization_id=org.id, entity_id=ent.id, domain=org.primary_domain, status="pending"))
    db.commit()
    db.refresh(ent)
    return ent


def default_entity(db: Session, org_id: int) -> Entity | None:
    """The group's first active entity: where rows go when nobody chose an entity."""
    return (db.query(Entity)
            .filter(Entity.organization_id == org_id, Entity.status == "active")
            .order_by(Entity.id)
            .execution_options(skip_tenant_filter=True)
            .first())
