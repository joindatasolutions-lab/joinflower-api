import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.routers import domicilios as candidate


@pytest.fixture
def db():
    engine = create_engine('sqlite://')
    with engine.connect() as conn:
        raw = conn.connection.driver_connection
        raw.create_function('translate', 3, lambda value, src, dst: value.translate(
            str.maketrans({c: dst[i] if i < len(dst) else '' for i, c in enumerate(src)})))
        raw.create_function('lower', 1, lambda value: value.lower() if value is not None else None)
        conn.execute(text("ATTACH DATABASE ':memory:' AS petalops"))
        for model in (*candidate._SEARCH_FIELDS, candidate.Produccion, candidate.EstadoPedido, candidate.Sucursal):
            conn.execute(CreateTable(model.__table__))
        conn.execute(candidate.Pedido.__table__.insert(), [
            dict(zip(('id_pedido', 'empresa_id', 'sucursal_id', 'numero_pedido', 'cliente_id'), row))
            for row in [(1,3,3,101074,1),(2,4,3,101074,2),(3,3,4,101074,1),(4,3,3,101075,3)]])
        conn.execute(text('INSERT INTO petalops.entrega (id_entrega,empresa_id,pedido_id,intentonumero,estadoentregaid) VALUES (10,3,1,2,4),(11,3,1,1,4),(12,4,2,1,4),(13,3,3,1,4),(14,3,4,1,4),(99,4,1,5,4)'))
        conn.execute(text("UPDATE petalops.entrega SET destinatario='Estefanía Portela', telefonodestino='3005551234', direccion='Calle 42', mensaje='Feliz cumpleaños', observaciones='Tocar timbre', barrioid=1, domiciliarioid=1, fechaentregaprogramada='2020-01-01 12:00:00' WHERE id_entrega IN (10,12,13)"))
        conn.execute(text("UPDATE petalops.entrega SET destinatario='Intento anterior' WHERE id_entrega=11"))
        conn.execute(text("INSERT INTO petalops.cliente (cliente_id,empresa_id,nombre_completo,email) VALUES (1,3,'Ángela Compradora','cliente@example.com'),(2,4,'Ajena','ajena@example.com')"))
        conn.execute(text("INSERT INTO petalops.empleado (id_empleado,empresa_id,nombre_empleado,cargo,activo) VALUES (1,3,'Óscar Mensajero','Domiciliario',1)"))
        conn.execute(text("INSERT INTO petalops.barrio (id_barrio,empresa_id,sucursal_id,zona_id,nombre_barrio,costo_domicilio,activo) VALUES (1,3,3,1,'Chicó',0,1)"))
        conn.execute(text("INSERT INTO petalops.estado_entrega (id_estado_entrega,codigo,nombre) VALUES (4,'ENTREGADO','Entregado')"))
        conn.execute(text("INSERT INTO petalops.producto (id_producto,empresa_id,nombre_producto,codigo_producto) VALUES (1,3,'Orquídea Rosada','FLOR-7'),(2,4,'Producto ajeno','AJENO')"))
        conn.execute(text("INSERT INTO petalops.pedido_detalle (id_pedido_detalle,empresa_id,sucursal_id,pedido_id,producto_id,observaciones_personalizados) VALUES (1,3,3,1,1,'Lazo amarillo'),(2,3,3,1,2,'')"))
        conn.execute(text("UPDATE petalops.pedido SET codigo_pedido='PED-AB7' WHERE id_pedido=1"))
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


@pytest.mark.parametrize('term', ['%', '_', '101074 OR 1=1', '12345678901', '9999999999999999999999999'])
def test_literal_search_no_match(db, term):
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, 3, term))).all() == []


def test_endpoint_accepts_q():
    app = FastAPI()
    app.include_router(candidate.router)
    params = app.openapi()['paths']['/domicilios']['get']['parameters']
    assert any(item['name'] == 'q' and item['in'] == 'query' for item in params)


def test_latest_attempt_tie_uses_largest_delivery_id(db):
    db.execute(text('INSERT INTO petalops.entrega (id_entrega,empresa_id,pedido_id,intentonumero,estadoentregaid) VALUES (15,3,1,2,4)'))
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, 3, '101074'))).all() == [(1, 15)]


@pytest.mark.parametrize('term', ['', '   '])
def test_blank_search_keeps_normal_listing(db, term):
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, None, term))).all() == db.execute(select(candidate._admin_delivery_ids(db, 3, None, None))).all()


@pytest.mark.parametrize('term', ['101074', 'Estefanía Portela', 'estefania portela', 'Portela',
    'ESTEFANÍA PORTELA', 'Estefani\u0301a Portela', '3005551234', '5551234', 'Calle 42',
    'angela compradora', 'cliente@example.com', 'chico', 'oscar',
    'orquidea', 'FLOR-7', 'lazo amarillo', 'PED-AB7', 'cumpleanos', 'timbre',
    'Portela orquidea', 'Portela entregado', 'Portela angela chico'])
def test_search_fields_and_terms_across_fields(db, term):
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, 3, term))).all() == [(1, 10)]


@pytest.mark.parametrize('term', ['Intento anterior', 'Producto ajeno'])
def test_old_attempt_and_foreign_product_do_not_match(db, term):
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, 3, term))).all() == []


def test_text_tenant_branch_and_latest_tie(db):
    assert set(db.execute(select(candidate._admin_delivery_ids(db, 3, None, 'Portela'))).all()) == {(1, 10), (3, 13)}
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, 4, 'Portela'))).all() == [(3, 13)]
    db.execute(text("INSERT INTO petalops.entrega (id_entrega,empresa_id,pedido_id,intentonumero,estadoentregaid,destinatario) VALUES (15,3,1,2,4,'Otra persona')"))
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, 3, 'Portela'))).all() == []


def test_order_number_takes_precedence_over_phone(db):
    db.execute(text("UPDATE petalops.entrega SET telefonodestino='101074' WHERE id_entrega=14"))
    assert db.execute(select(candidate._admin_delivery_ids(db, 3, 3, '101074'))).all() == [(1, 10)]


def test_text_query_is_bound_and_never_ranks_history(db):
    query = select(candidate._admin_delivery_ids(db, 3, 3, "Portela'"))
    compiled = query.compile(dialect=postgresql.dialect())
    assert 'row_number' not in str(compiled).lower()
    assert "Portela'" not in str(compiled)
    assert "%portela'%" in compiled.params.values()


def test_list_all_dates_and_states_preserves_contract(db, monkeypatch):
    from datetime import date
    from types import SimpleNamespace
    db.execute(text("INSERT INTO petalops.sucursal (id_sucursal,empresa_id,nombre_sucursal,estado) VALUES (3,3,'Principal','Activo'),(4,3,'Otra','Activo'),(5,4,'Ajena','Activo')"))
    db.execute(text("INSERT INTO petalops.produccion (id_produccion,empresa_id,sucursal_id,pedido_id,fecha_programada_produccion,estado_produccion_id,prioridad) VALUES (1,3,3,1,'2020-01-01',4,'MEDIA')"))
    monkeypatch.setattr(candidate.produccion_service, 'estado_produccion_id', lambda *args: 4)
    auth = SimpleNamespace(empresaID=3, esGlobalJoin=False, rol='Admin')
    def listing(**kwargs):
        return candidate.listar_admin(empresa_id=3, sucursal_id=3, fecha=date(2026, 11, 29), db=db, auth=auth, **kwargs)
    for term in ['101074', 'Estefanía Portela', 'estefania portela', 'Portela']:
        result = listing(filtro='todos', search=term)
        assert result.total == 1
        assert result.items[0].idEntrega == 10
        assert result.items[0].estado == 'Entregado'
        assert set(result.model_dump()) == {'items', 'total'}
    assert listing(filtro='hoy', search='Portela').total == 0
    assert listing(filtro='todos', search=None).total == 1
    db.execute(text("UPDATE petalops.entrega SET tipoentrega='recoger' WHERE id_entrega=10"))
    assert listing(filtro='todos', search='Portela').total == 0
    with pytest.raises(HTTPException) as exc:
        candidate.listar_admin(empresa_id=4, sucursal_id=5, filtro='todos', fecha=date.today(), db=db, auth=auth, search='Portela')
    assert exc.value.status_code == 403


def test_text_search_does_not_require_zone_table(db):
    tables = db.execute(text("SELECT name FROM petalops.sqlite_master WHERE type='table'")).scalars().all()
    assert 'zona' not in tables
    query = select(candidate._admin_delivery_ids(db, 3, 3, 'Estefan\u00eda Portela'))
    assert 'petalops.zona' not in str(query.compile(dialect=postgresql.dialect()))
    assert db.execute(query).all() == [(1, 10)]
