import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from sqlalchemy.dialects import postgresql

from app.routers import domicilios as candidate


@pytest.fixture
def db():
    engine = create_engine('sqlite://')
    with engine.connect() as conn:
        conn.execute(text("ATTACH DATABASE ':memory:' AS petalops"))
        conn.execute(text('CREATE TABLE petalops.pedido (id_pedido INTEGER, empresa_id INTEGER, sucursal_id INTEGER, numero_pedido INTEGER)'))
        conn.execute(text('CREATE TABLE petalops.entrega (id_entrega INTEGER, empresa_id INTEGER, pedido_id INTEGER, intentonumero INTEGER)'))
        conn.execute(text('INSERT INTO petalops.pedido VALUES (1,3,3,101074),(2,4,3,101074),(3,3,4,101074),(4,3,3,101075)'))
        conn.execute(text('INSERT INTO petalops.entrega VALUES (10,3,1,2),(11,3,1,1),(12,4,2,1),(13,3,3,1),(14,3,4,1),(99,4,1,5)'))
        with Session(bind=conn) as session:
            yield session
    engine.dispose()


@pytest.mark.parametrize('term', ['101074', '#101074', ' 101074 ', '000101074'])
def test_exact_order_tenant_branch_and_latest_attempt(db, term):
    query = candidate._admin_delivery_ids(db, 3, 3, term)
    assert db.execute(select(query)).all() == [(1, 10)]


def test_no_match_returns_empty(db):
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, 3, '101'))).all() == []


def test_all_branches_still_excludes_other_tenants(db):
    assert set(db.execute(select(candidate._admin_delivery_ids(db, 3, None, '101074'))).all()) == {(1, 10), (3, 13)}


def test_query_does_not_rank_entire_history_or_cast_number(db):
    query = select(candidate._admin_delivery_ids(db, 3, 3, '101074'))
    sql = str(query.compile(dialect=postgresql.dialect())).lower()
    assert 'row_number' not in sql
    assert 'cast(' not in sql
    assert 'numero_pedido =' in sql
    assert 'limit' in sql


def test_empty_search_keeps_normal_listing(db):
    assert len(db.execute(select(candidate._admin_delivery_ids(db, 3, None, None))).all()) == 3


@pytest.mark.parametrize('term', ['%', '101074 OR 1=1', '12345678901'])
def test_invalid_search_never_loads_history(db, term):
    with pytest.raises(HTTPException) as exc:
        candidate._admin_delivery_ids(db, 3, 3, term)
    assert exc.value.status_code == 422


def test_endpoint_accepts_q():
    app = FastAPI()
    app.include_router(candidate.router)
    params = app.openapi()['paths']['/domicilios']['get']['parameters']
    assert any(item['name'] == 'q' and item['in'] == 'query' for item in params)


def test_latest_attempt_tie_uses_largest_delivery_id(db):
    db.execute(text('INSERT INTO petalops.entrega VALUES (15,3,1,2)'))
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, 3, '101074'))).all() == [(1, 15)]


@pytest.mark.parametrize('term', ['', '   '])
def test_blank_search_keeps_normal_listing(db, term):
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, None, term))).all() == db.execute(select(candidate._admin_delivery_ids(db, 3, None, None))).all()
