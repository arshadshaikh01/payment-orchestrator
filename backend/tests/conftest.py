from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.db import Base, get_db
from app.domain.routing import breaker_registry
from app.gateways.mock_bank import GATEWAYS, reset_all_gateways
from app.main import app

settings = get_settings()

test_engine = create_engine(
    settings.test_database_url,
    pool_size=60,
    max_overflow=20,
    pool_pre_ping=True,
)
TestSessionLocal = sessionmaker(bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False)


@pytest.fixture(scope="session", autouse=True)
def setup_test_schema() -> Generator[None, None, None]:
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    yield
    Base.metadata.drop_all(bind=test_engine)


@pytest.fixture(autouse=True)
def clean_state() -> Generator[None, None, None]:
    with test_engine.begin() as conn:
        conn.execute(text("TRUNCATE TABLE payment_events, payment_attempts, payments RESTART IDENTITY CASCADE"))
    reset_all_gateways()
    for gw in GATEWAYS.values():
        gw.configure(min_latency_ms=0, max_latency_ms=0)
    breaker_registry.reset_all()
    yield
    reset_all_gateways()
    breaker_registry.reset_all()


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    session = TestSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    def override_get_db() -> Generator[Session, None, None]:
        db = TestSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
