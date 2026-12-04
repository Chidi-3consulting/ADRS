"""Every governed row belongs to an entity of its own group; checked on every save.

New rows that do not name an entity get one: a record takes its category's entity, a RoPA
entry or DPIA its category's, a consent receipt its record's, anything else the group's
default entity (created on first use for a group that has none). Naming an entity of another
group, a record entity different from its category's, or a unit of another entity is refused.
Moving a record to a category of another entity moves the record with it."""
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session


class EntityMismatch(ValueError):
    pass


def _models():
    from app import models as m
    return m


def _pending_default(session, org_id):
    m = _models()
    for obj in session.new:
        if isinstance(obj, m.Entity) and obj.organization_id == org_id:
            return obj
    return None


def _default_for(session, org_id):
    """An Entity (persistent or pending) to put rows of this group in, creating one if needed."""
    m = _models()
    ent = _pending_default(session, org_id)
    if ent is not None:
        return ent
    from app.domain.org.structure import default_entity
    ent = default_entity(session, org_id)
    if ent is not None:
        return ent
    org = session.get(m.Organization, org_id)
    if org is None:
        return None
    ent = m.Entity(organization_id=org_id, name=org.name, country=(org.country or "NG"), timezone="UTC")
    session.add(ent)
    return ent


def _ref(obj):
    """The entity a row points at: an id, a pending Entity, or None."""
    if obj.entity_id is not None:
        return obj.entity_id
    ent = obj.__dict__.get("entity")
    return ent


def _assign(obj, ref):
    m = _models()
    if isinstance(ref, m.Entity):
        if ref.id is not None:
            obj.entity_id = ref.id
        else:
            obj.entity = ref
    elif ref is not None:
        obj.entity_id = ref


def _org_of(session, ref, cache):
    m = _models()
    if isinstance(ref, m.Entity):
        return ref.organization_id
    if ref not in cache:
        ent = session.get(m.Entity, ref)
        cache[ref] = ent.organization_id if ent is not None else None
    return cache[ref]


def _same(a, b):
    m = _models()
    if isinstance(a, m.Entity) and a.id is not None:
        a = a.id
    if isinstance(b, m.Entity) and b.id is not None:
        b = b.id
    return a is b or (a is not None and a == b)


def _category(session, obj):
    m = _models()
    cat = obj.__dict__.get("category")
    if cat is not None and (obj.category_id is None or cat.id == obj.category_id):
        return cat
    return session.get(m.DataCategory, obj.category_id) if obj.category_id is not None else None


def _changed(obj, attr):
    return inspect(obj).attrs[attr].history.has_changes()


def _check_record(session, rec, is_new, cache):
    m = _models()
    cat = _category(session, rec)
    if cat is not None and (is_new or _changed(rec, "category_id")):
        wanted = _ref(cat)
        if is_new and _ref(rec) is not None and not _same(_ref(rec), wanted):
            raise EntityMismatch("a record's entity must be its category's entity")
        _assign(rec, wanted)
    if rec.unit_id is not None and (is_new or _changed(rec, "unit_id") or _changed(rec, "entity_id")):
        unit = session.get(m.Unit, rec.unit_id)
        if unit is None or not _same(unit.entity_id, _ref(rec)):
            raise EntityMismatch("a record's unit must belong to the record's entity")


def _fill_other(session, obj):
    m = _models()
    source = None
    if isinstance(obj, (m.RopaEntry, m.DpiaAssessment)) and obj.category_id is not None:
        source = session.get(m.DataCategory, obj.category_id)
    elif isinstance(obj, m.ConsentReceipt) and obj.record_id is not None:
        source = session.get(m.DataRecord, obj.record_id)
    if source is not None and source.organization_id == obj.organization_id:
        _assign(obj, _ref(source))


@event.listens_for(Session, "before_flush")
def _fill_and_check_entities(session, flush_context, instances):
    m = _models()
    scoped = (m.DataCategory, m.DataRecord, m.RopaEntry, m.DpiaAssessment, m.BreachIncident, m.ConsentReceipt)
    new = [o for o in session.new if isinstance(o, scoped)]
    dirty = [o for o in session.dirty if isinstance(o, scoped)]
    if not new and not dirty:
        return
    # categories first: records and others take their entity from them
    order = (m.DataCategory, m.DataRecord, m.ConsentReceipt)
    rank = lambda o: next((i for i, c in enumerate(order) if isinstance(o, c)), len(order))  # noqa: E731
    cache: dict = {}
    with session.no_autoflush:
        for obj in sorted(new, key=rank):
            if isinstance(obj, m.DataRecord):
                _check_record(session, obj, True, cache)
            elif _ref(obj) is None:
                _fill_other(session, obj)
            if _ref(obj) is None and obj.organization_id is not None:
                _assign(obj, _default_for(session, obj.organization_id))
            ref = _ref(obj)
            if ref is not None and _org_of(session, ref, cache) != obj.organization_id:
                raise EntityMismatch("a row cannot belong to another organisation's entity")
        for obj in dirty:
            if isinstance(obj, m.DataRecord):
                _check_record(session, obj, False, cache)
            if _changed(obj, "entity_id"):
                ref = _ref(obj)
                if ref is not None and _org_of(session, ref, cache) != obj.organization_id:
                    raise EntityMismatch("a row cannot belong to another organisation's entity")
