import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["APP_ENV"] = "test"
# Most tests sign in Owners and Administrators without 2FA; tests/test_twofa_policy.py turns the rule on.
os.environ["SAFEDATA_REQUIRE_ADMIN_2FA"] = "0"
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "sqlite:///" + os.path.join(ROOT, "test.db").replace("\\", "/")
)
sys.path.insert(0, ROOT)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

import app.models  # noqa: E402,F401  (register all models)
from app.auth import hash_password  # noqa: E402
from app.database import Base, SessionLocal, engine, get_db  # noqa: E402
from app.models import Organization, SystemSetting, User  # noqa: E402
from main import app  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _schema():
    url = str(engine.url)
    if not (url.startswith("sqlite") or "test" in url.lower()):
        pytest.exit(
            f"Refusing to drop_all on a non-test database ({engine.url.render_as_string()}); "
            "point TEST_DATABASE_URL at a SQLite file or a database whose URL contains 'test'.",
            returncode=2,
        )
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


def _truncate_all():
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            names = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
            conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
        else:
            for table in reversed(Base.metadata.sorted_tables):
                conn.execute(table.delete())


@pytest.fixture(scope="function")
def db():
    _truncate_all()
    session = SessionLocal()
    # Enterprise: no plan limits, so a test adds as many companies, people and records as it
    # needs; tests/test_plan_limits.py moves the group to a smaller plan to test the limits.
    org = Organization(name="Test Organisation", slug="test-org", primary_domain="test.local",
                       country="NG", tier="core", status="active", plan="enterprise")
    session.add(org)
    session.commit()
    assert org.id == 1, "seed organisation must receive id 1"
    from app.domain.org.structure import create_default_entity
    session.info["test_entity_id"] = create_default_entity(session, org).id
    yield session
    session.close()


@pytest.fixture
def entity_id(db):
    """The seed organisation's default entity."""
    return db.info["test_entity_id"]


@pytest.fixture(scope="function")
def client(db):
    def override_get_db():
        try:
            yield db
        finally:
            from app.core.tenancy import clear
            clear(db)  # the app gets a fresh session per request; the shared test one must forget
    from app.core import sessions
    app.dependency_overrides[get_db] = override_get_db
    sessions._provider = lambda: db
    yield TestClient(app)
    sessions._provider = None
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def auth_user(db):
    user = User(organization_id=1, name="Test Admin User", email="test@admin.com",
                password_hash=hash_password("Str0ng!Pass#99"), role="admin", is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    from app.domain.org.memberships import grant
    grant(db, user.id, 1, "admin")
    return user


@pytest.fixture
def auth_header(auth_user):
    return auth_user


@pytest.fixture
def login_as(db):
    """Sign a test client in as a user without going through the login form."""
    from app.core import sessions
    sessions._provider = lambda: db

    def _login(client, user, org_id=None):
        org = db.get(Organization, org_id or user.organization_id)
        client.cookies.set(sessions.AUTH_COOKIE, sessions.create_for_test(db, user, org))
    return _login


@pytest.fixture
def make_user(db):
    """A verified, active user holding one role through a membership (legacy User.role in step)."""
    import itertools

    from app.core.clock import utcnow
    from app.core.permissions import LEGACY_ROLE
    from app.models import Membership
    counter = itertools.count(1)

    def _make(role="owner", email=None, org_id=1, scope_type="group", scope_id=None, password="Xyq9$mNpL2!k"):
        u = User(organization_id=org_id, name=f"{role} {next(counter)}",
                 email=email or f"{role}-{next(counter)}@test.local",
                 password_hash=hash_password(password), role=LEGACY_ROLE[role], is_active=True,
                 email_verified_at=utcnow())
        db.add(u)
        db.commit()
        db.add(Membership(user_id=u.id, organization_id=org_id, scope_type=scope_type,
                          scope_id=scope_id if scope_id is not None else org_id, role=role))
        db.commit()
        return u
    return _make


def confirm_email(db, email):
    """Stand-in for clicking the link in the sign-up confirmation email."""
    from app.core.clock import utcnow
    user = db.query(User).filter(User.email == email.lower()).one()
    user.email_verified_at = utcnow()
    db.commit()
