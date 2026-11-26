from datetime import date, datetime
from decimal import Decimal

import pytest
from fastapi import HTTPException

from app.routers import contabilidad as contabilidad_router
from app.routers.contabilidad import (
    _caja_totales_sql,
    _calculate_nueva_base,
    _domiciliario_pedidos_params,
    _domiciliario_pedidos_sql,
    _domiciliario_resumen,
    _florist_rows_sql,
    _parse_query_date,
    _apply_live_cash,
    _row_to_domiciliario_pedido_item,
    _row_to_florist_item,
    _row_to_caja_item,
    listar_cierres_caja,
    actualizar_gasto_caja,
    eliminar_gasto_caja,
    obtener_pedidos_domiciliario_contabilidad,
    obtener_resumen_floristas_contabilidad,
)
from app.schemas.contabilidad import CajaCierreRequest, CajaGastoCreateRequest
from app.services import caja_service


def test_caja_cierre_request_accepts_camel_case():
    payload = CajaCierreRequest(
        empresaID=1,
        sucursalID=2,
        fechaOperacion="2026-06-30",
        baseInicial=100000,
        efectivo=70000,
        gasto=15000,
        totalEfectivo=155000,
        montoGuardado=40000,
        totalContado=152000,
        nuevaBase=115000,
        usuarioID=9,
    )

    assert payload.empresaID == 1
    assert payload.sucursalID == 2
    assert payload.fechaOperacion == date(2026, 6, 30)
    assert payload.baseInicial == Decimal("100000")
    assert payload.efectivo == Decimal("70000")
    assert payload.gasto == Decimal("15000")
    assert payload.totalEfectivo == Decimal("155000")
    assert payload.montoGuardado == Decimal("40000")
    assert payload.totalContado == Decimal("152000")
    assert payload.nuevaBase == Decimal("115000")
    assert payload.usuarioID == 9


def test_caja_gasto_request_normalizes_frontend_values():
    payload = CajaGastoCreateRequest(
        empresaID=3,
        sucursalID=2,
        fecha="27/10/2026",
        concepto="Transporte",
        descripcion="Compra urgente",
        monto="$ 25.000",
        usuarioID=9,
    )

    assert payload.fechaOperacion == date(2026, 10, 27)
    assert payload.monto == Decimal("25000")
    assert payload.concepto == "Transporte"


def test_caja_gasto_request_rejects_zero_amount():
    with pytest.raises(ValueError):
        CajaGastoCreateRequest(
            empresaID=3,
            sucursalID=2,
            fecha="2026-10-27",
            concepto="Otros",
            monto=0,
        )


def test_caja_gasto_request_supports_corrected_expense_values():
    payload = CajaGastoCreateRequest(
        empresaID=4,
        sucursalID=2,
        fecha="2026-11-11",
        concepto="Servicios",
        descripcion="Valor corregido por error humano",
        monto="35.500",
        usuarioID=9,
    )

    assert payload.fechaOperacion == date(2026, 11, 11)
    assert payload.monto == Decimal("35500")
    assert payload.descripcion == "Valor corregido por error humano"


def test_caja_cierre_request_accepts_snake_case():
    payload = CajaCierreRequest(
        empresa_id=1,
        sucursal_id=2,
        fecha="2026-06-30",
        base=100000,
        efectivo_ventas=70000,
        total_gastos=15000,
        total_efectivo=155000,
        guardado=40000,
        nueva_base=130000,
        usuario_id=9,
    )

    assert payload.empresaID == 1
    assert payload.sucursalID == 2
    assert payload.fechaOperacion == date(2026, 6, 30)
    assert payload.baseInicial == Decimal("100000")
    assert payload.efectivo == Decimal("70000")
    assert payload.gasto == Decimal("15000")
    assert payload.totalEfectivo == Decimal("155000")
    assert payload.montoGuardado == Decimal("40000")
    assert payload.nuevaBase == Decimal("130000")
    assert payload.usuarioID == 9


def test_caja_cierre_request_accepts_front_formatted_values():
    payload = CajaCierreRequest(
        empresaID=1,
        sucursalID=1,
        fecha="12/06/2026",
        base="0.00",
        efectivo="$602.000",
        gasto="0.00",
        totalEfectivo="$602.000",
        guardado="0.00",
        nuevaBase="$602.000",
    )

    assert payload.fechaOperacion == date(2026, 6, 12)
    assert payload.baseInicial == Decimal("0.00")
    assert payload.efectivo == Decimal("602000")
    assert payload.gasto == Decimal("0.00")
    assert payload.totalEfectivo == Decimal("602000")
    assert payload.montoGuardado == Decimal("0.00")
    assert payload.nuevaBase == Decimal("602000")


def test_caja_cierre_request_accepts_negative_calculated_balances():
    payload = CajaCierreRequest(
        empresaID=2,
        sucursalID=1,
        fecha="24/09/2026",
        base=100000,
        efectivo="$70.000",
        gasto=180000,
        totalEfectivo="$-10.000",
        guardado=0,
        nuevaBase="$-10.000",
    )

    assert payload.baseInicial == Decimal("100000")
    assert payload.efectivo == Decimal("70000")
    assert payload.gasto == Decimal("180000")
    assert payload.totalEfectivo == Decimal("-10000")
    assert payload.montoGuardado == Decimal("0")
    assert payload.nuevaBase == Decimal("-10000")


def test_parse_query_date_accepts_frontend_display_format():
    assert _parse_query_date("11/06/2026") == date(2026, 6, 11)
    assert _parse_query_date("2026-06-11") == date(2026, 6, 11)


def test_row_to_caja_item_maps_nulls_to_contract_defaults():
    item = _row_to_caja_item(
        {
            "fecha": date(2026, 6, 30),
            "base": Decimal("100000"),
            "efectivo": None,
            "gasto": None,
            "total_efectivo": Decimal("170000"),
            "guardado": Decimal("40000"),
            "nueva_base": Decimal("130000"),
            "total_contado": None,
            "sobrante": Decimal("0"),
            "faltante": Decimal("0"),
            "observacion": None,
        }
    )

    assert item.efectivo_ventas == Decimal("0")
    assert item.total_gastos == Decimal("0")
    assert item.total_contado is None
    assert item.sobrante == Decimal("0")
    assert item.faltante == Decimal("0")
    assert item.observacion == ""


def test_apply_live_cash_updates_stale_history_without_inventing_arqueo():
    item = _row_to_caja_item(
        {
            "fecha": date(2026, 11, 11),
            "base": Decimal("1219520"),
            "efectivo": Decimal("0"),
            "gasto": Decimal("0"),
            "total_efectivo": Decimal("1219520"),
            "guardado": Decimal("0"),
            "nueva_base": Decimal("1219520"),
            "total_contado": None,
            "sobrante": Decimal("0"),
            "faltante": Decimal("0"),
            "observacion": "",
        }
    )

    refreshed = _apply_live_cash(item, Decimal("180000"))

    assert refreshed.efectivo_ventas == Decimal("180000")
    assert refreshed.total_efectivo == Decimal("1399520")
    assert refreshed.nueva_base == Decimal("1399520")
    assert refreshed.total_contado is None
    assert refreshed.sobrante == Decimal("0")
    assert refreshed.faltante == Decimal("0")


def test_listar_cierres_caja_rejects_invalid_date_range():
    with pytest.raises(HTTPException) as exc:
        listar_cierres_caja(
            empresa_id=1,
            sucursal_id=1,
            fecha_desde_raw="2026-07-01",
            fecha_hasta_raw="2026-06-30",
            db=None,
            auth=None,
        )

    assert exc.value.status_code == 400


class _NoViewDb:
    def execute(self, *_args, **_kwargs):
        return self

    def first(self):
        return (False,)


def test_caja_totales_sql_reads_unified_caja_table():
    sql = _caja_totales_sql(_NoViewDb(), single_day=False)

    assert "petalops.caja" in sql
    assert "petalops.caja_apertura_cierre" not in sql
    assert "petalops.caja_gasto" not in sql
    assert "vw_contabilidad_resumen_ventas_diario" not in sql


def test_calculate_nueva_base_subtracts_gastos_and_guardado():
    assert _calculate_nueva_base(
        base_inicial=Decimal("100000"),
        efectivo_ventas=Decimal("70000"),
        total_gastos=Decimal("15000"),
        monto_guardado=Decimal("40000"),
    ) == Decimal("115000")


def test_calculate_cierre_registers_shortage_without_negative_base():
    result = caja_service.calculate_cierre(
        base_inicial=Decimal("200000"),
        efectivo_ventas=Decimal("500000"),
        total_gastos=Decimal("100000"),
        total_contado=Decimal("590000"),
        monto_guardado=Decimal("500000"),
    )

    assert result == (
        Decimal("600000"),
        Decimal("590000"),
        Decimal("0"),
        Decimal("10000"),
        Decimal("90000"),
    )


def test_calculate_cierre_registers_surplus():
    result = caja_service.calculate_cierre(
        base_inicial=Decimal("100000"),
        efectivo_ventas=Decimal("200000"),
        total_gastos=Decimal("50000"),
        total_contado=Decimal("260000"),
        monto_guardado=Decimal("200000"),
    )

    assert result[2:] == (Decimal("10000"), Decimal("0"), Decimal("60000"))


def test_calculate_cierre_without_count_keeps_pending_arqueo_and_persists_petty_cash():
    result = caja_service.calculate_cierre(
        base_inicial=Decimal("60100"),
        efectivo_ventas=Decimal("514000"),
        total_gastos=Decimal("22000"),
        total_contado=None,
        monto_guardado=Decimal("500000"),
    )

    assert result == (
        Decimal("552100"),
        None,
        Decimal("0"),
        Decimal("0"),
        Decimal("52100"),
    )


@pytest.mark.parametrize(
    ("total_gastos", "total_contado", "monto_guardado", "code"),
    [
        (Decimal("310000"), Decimal("0"), Decimal("0"), "gastos_exceden_disponible"),
        (Decimal("0"), Decimal("250000"), Decimal("260000"), "guardado_excede_contado"),
        (Decimal("0"), None, Decimal("310000"), "guardado_excede_contado"),
    ],
)
def test_calculate_cierre_rejects_values_that_create_negative_cash(
    total_gastos, total_contado, monto_guardado, code
):
    with pytest.raises(ValueError, match=code):
        caja_service.calculate_cierre(
            base_inicial=Decimal("100000"),
            efectivo_ventas=Decimal("200000"),
            total_gastos=total_gastos,
            total_contado=total_contado,
            monto_guardado=monto_guardado,
        )


def test_florist_rows_sql_uses_required_accounting_filters():
    sql = _florist_rows_sql()

    assert "pr.empresa_id = :empresa_id" in sql
    assert "pr.empleado_id IS NOT NULL" in sql
    assert "pr.fecha_programada_produccion::date BETWEEN :fecha_desde AND :fecha_hasta" in sql
    assert "(:sucursal_id IS NULL OR pr.sucursal_id = :sucursal_id)" in sql
    assert "SUM(COALESCE(NULLIF(pd.cantidad, 0), 1))" in sql
    assert "JOIN petalops.empleado emp" in sql


def test_row_to_florist_item_returns_frontend_contract_numbers():
    item = _row_to_florist_item(
        {
            "id": 12,
            "nombre": "Laura Martinez",
            "tipo": "Interno",
            "pedidos": Decimal("38"),
            "arreglos": Decimal("52"),
            "totalVendido": Decimal("4200000"),
            "promedio": Decimal("80769"),
            "completados": Decimal("48"),
            "enProceso": Decimal("2"),
            "pendientes": Decimal("1"),
            "cancelados": Decimal("1"),
            "tiempoPromedioMin": Decimal("36"),
            "reasignaciones": Decimal("0"),
        }
    )

    assert item.id == 12
    assert item.arreglos == 52
    assert item.totalVendido == 4200000
    assert item.tiempoPromedioMin == 36
    assert item.reasignaciones == 0


def test_domiciliario_pedidos_sql_uses_accounting_scope_and_order():
    sql = _domiciliario_pedidos_sql()

    assert "SELECT DISTINCT ON (e.pedido_id)" in sql
    assert "le.domiciliarioid = :domiciliario_id" in sql
    assert "COALESCE(e.sucursalid, p_scope.sucursal_id) = :sucursal_id" in sql
    assert "fecha_referencia" in sql
    assert "petalops.zona" not in sql
    assert "ORDER BY" in sql
    assert "DESC" in sql


def test_domiciliario_pedidos_params_normalizes_estado_entrega_and_dates():
    params = _domiciliario_pedidos_params(
        empresa_id=1,
        sucursal_id=2,
        domiciliario_id=12,
        fecha_desde=date(2026, 8, 1),
        fecha_hasta=date(2026, 8, 12),
        estado_entrega="No Entregado",
    )

    assert params["estado_entrega"] == "no_entregado"
    assert params["fecha_desde"] == datetime(2026, 8, 1, 0, 0)
    assert params["fecha_hasta"] == datetime(2026, 8, 13, 0, 0)


def test_row_to_domiciliario_pedido_item_returns_frontend_contract():
    item = _row_to_domiciliario_pedido_item(
        {
            "id_pedido": 1234,
            "numero_pedido": "P-1234",
            "fecha_pedido": datetime(2026, 8, 12, 9, 0),
            "fechaentrega": datetime(2026, 8, 12, 12, 5),
            "fecha_referencia": datetime(2026, 8, 12, 12, 5),
            "cliente": "Ana Gomez",
            "telefono": "3001234567",
            "direccion": "Calle 10 # 20-30",
            "barrio": "Chapinero",
            "zona": "Norte",
            "estado_pedido": "Aprobado",
            "estado_entrega": "Entregado",
            "estado_entrega_codigo": "entregado",
            "valor_domicilio": Decimal("15000"),
            "total_pedido": Decimal("125000"),
            "fechaasignacion": datetime(2026, 8, 12, 10, 30),
            "fechasalida": datetime(2026, 8, 12, 11, 10),
            "tiempo_entrega_min": 95,
            "observaciones": "",
            "observaciongeneral": "Sin timbre",
            "motivonoentregado": None,
        },
        {"metodoPago": "Efectivo", "cuentaBancaria": None},
    )

    assert item.pedidoID == 1234
    assert item.numeroPedido == "P-1234"
    assert item.fechaEntrega == date(2026, 8, 12)
    assert item.estadoPedido == "APROBADO"
    assert item.estadoEntrega == "ENTREGADO"
    assert item.valorDomicilio == Decimal("15000")
    assert item.medioPago == "Efectivo"
    assert item.cuentaPago == "Efectivo"
    assert item.horaAsignacion == "10:30"
    assert item.horaEnRuta == "11:10"
    assert item.horaEntrega == "12:05"
    assert item.tiempoEntregaMin == 95
    assert item.observaciones == "Sin timbre"


def test_row_to_domiciliario_pedido_item_uses_canonical_delivery_state_code():
    item = _row_to_domiciliario_pedido_item(
        {
            "id_pedido": 3399,
            "numero_pedido": "FLR-97753",
            "cliente": "Cliente",
            "estado_entrega": "No entregado",
            "estado_entrega_codigo": "no_entregado",
            "valor_domicilio": Decimal("15000"),
            "total_pedido": Decimal("125000"),
            "motivonoentregado": "Cliente no disponible",
        }
    )

    assert item.estadoEntrega == "NO_ENTREGADO"
    assert item.novedad == "Cliente no disponible"


def test_domiciliario_resumen_counts_statuses_and_money():
    rows = [
        {"estado_entrega_codigo": "entregado", "reprogramadapara": None},
        {"estado_entrega_codigo": "no_entregado", "reprogramadapara": None},
        {"estado_entrega_codigo": "asignado", "reprogramadapara": datetime(2026, 8, 13, 9, 0)},
    ]
    items = [
        _row_to_domiciliario_pedido_item(
            {
                **row,
                "id_pedido": idx,
                "numero_pedido": str(idx),
                "cliente": "Cliente",
                "valor_domicilio": Decimal("10000"),
                "total_pedido": Decimal("50000"),
            }
        )
        for idx, row in enumerate(rows, start=1)
    ]

    resumen = _domiciliario_resumen(items, rows)

    assert resumen.pedidos == 3
    assert resumen.entregados == 1
    assert resumen.noEntregados == 1
    assert resumen.reprogramados == 1
    assert resumen.totalDomicilios == Decimal("30000.00")
    assert resumen.promedioDomicilio == Decimal("10000.00")


class _ResumenResult:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return self.rows


class _ResumenDb:
    def __init__(self):
        self.params = None

    def execute(self, statement, params=None):
        self.params = params
        return _ResumenResult(
            [
                {
                    "id": 12,
                    "nombre": "Laura Martinez",
                    "tipo": "Interno",
                    "pedidos": 38,
                    "arreglos": 52,
                    "totalVendido": 4200000,
                    "promedio": 80769,
                    "completados": 48,
                    "enProceso": 2,
                    "pendientes": 1,
                    "cancelados": 1,
                    "tiempoPromedioMin": 36,
                    "reasignaciones": 0,
                }
            ]
        )


def test_obtener_resumen_floristas_contabilidad_returns_florist_rows(monkeypatch):
    monkeypatch.setattr("app.routers.contabilidad.assert_same_empresa", lambda *_args, **_kwargs: None)
    db = _ResumenDb()

    response = obtener_resumen_floristas_contabilidad(
        empresa_id=1,
        sucursal_id=None,
        fecha_desde_raw="2026-06-01",
        fecha_hasta_raw="2026-06-30",
        db=db,
        auth=object(),
    )

    assert db.params["empresa_id"] == 1
    assert db.params["sucursal_id"] is None
    assert response.floristRows[0].id == 12
    assert response.floristRows[0].arreglos == 52


class _DomiciliarioPedidosDb:
    def query(self, *args):
        return self

    def filter(self, *args):
        return self

    def first(self):
        return (2,)  # Existing branch in company 1.

    def __init__(self):
        self.params = []

    def execute(self, statement, params=None):
        sql = str(statement)
        self.params.append(params)
        if "FROM petalops.empleado emp" in sql and "LIMIT 1" in sql:
            return _ResumenResult(
                [
                    {
                        "id": 12,
                        "nombre": "Carlos Perez",
                        "tipo": "Interno",
                    }
                ]
            )
        return _ResumenResult(
            [
                {
                    "domiciliario_id": 12,
                    "domiciliario_nombre": "Carlos Perez",
                    "domiciliario_tipo": "Interno",
                    "id_pedido": 1234,
                    "numero_pedido": "P-1234",
                    "fecha_pedido": datetime(2026, 8, 12, 9, 0),
                    "fechaentrega": datetime(2026, 8, 12, 12, 5),
                    "fecha_referencia": datetime(2026, 8, 12, 12, 5),
                    "cliente": "Ana Gomez",
                    "telefono": "3001234567",
                    "direccion": "Calle 10 # 20-30",
                    "barrio": "Chapinero",
                    "zona": "Norte",
                    "estado_pedido": "Aprobado",
                    "estado_entrega": "Entregado",
                    "estado_entrega_codigo": "entregado",
                    "valor_domicilio": Decimal("15000"),
                    "total_pedido": Decimal("125000"),
                    "fechaasignacion": datetime(2026, 8, 12, 10, 30),
                    "fechasalida": datetime(2026, 8, 12, 11, 10),
                    "tiempo_entrega_min": 95,
                    "observaciones": "",
                    "observaciongeneral": "",
                    "motivonoentregado": None,
                    "reprogramadapara": None,
                }
            ]
        )


def test_obtener_pedidos_domiciliario_contabilidad_returns_items(monkeypatch):
    monkeypatch.setattr("app.routers.contabilidad.assert_same_empresa", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "app.routers.pedido._load_pago_resumen_batch",
        lambda *_args, **_kwargs: {1234: {"metodoPago": "Efectivo", "cuentaBancaria": None}},
    )
    db = _DomiciliarioPedidosDb()

    response = obtener_pedidos_domiciliario_contabilidad(
        domiciliario_id=12,
        empresa_id=1,
        sucursal_id=2,
        fecha_desde_raw="2026-08-01",
        fecha_hasta_raw="2026-08-12",
        estado_entrega="entregado",
        db=db,
        auth=object(),
    )

    assert db.params[1]["estado_entrega"] == "entregado"
    assert response.domiciliario.id == 12
    assert response.resumen.pedidos == 1
    assert response.resumen.entregados == 1
    assert response.items[0].pedidoID == 1234
    assert response.items[0].medioPago == "Efectivo"


class _FakePedido:
    empresaID = 1
    sucursalID = 2
    fechaPedido = datetime(2026, 6, 30, 14, 30)


class _FakeResult:
    def __init__(self, value=None):
        self.value = value

    def first(self):
        return self.value

    def mappings(self):
        return self


class _CajaRefreshDb:
    def __init__(self):
        self.upsert_params = None
        self.cash_sum_sql = None

    def execute(self, statement, params=None):
        sql = str(statement)
        if "to_regclass" in sql:
            return _FakeResult((True,))
        if "information_schema.columns" in sql:
            return _FakeResult((1,))
        if "SUM(pm.monto)" in sql:
            self.cash_sum_sql = sql
            return _FakeResult((Decimal("3000"),))
        if "SELECT base, gasto, guardado" in sql:
            return _FakeResult(None)
        if "SELECT nueva_base" in sql:
            return _FakeResult((Decimal("0"),))
        if "INSERT INTO petalops.caja" in sql:
            self.upsert_params = params
            return _FakeResult(None)
        return _FakeResult(None)


class _CajaMixedPaymentsDb(_CajaRefreshDb):
    def __init__(self):
        super().__init__()
        self.legacy_cash_sum_sql = None

    def execute(self, statement, params=None):
        sql = str(statement)
        if "SUM(pa.monto)" in sql:
            self.legacy_cash_sum_sql = sql
            return _FakeResult((Decimal("2000"),))
        return super().execute(statement, params)


def test_refresh_caja_por_pedido_accumulates_cash_total_for_day():
    db = _CajaRefreshDb()

    caja_service.refresh_caja_por_pedido(db, pedido=_FakePedido(), usuario_id=9)

    assert db.upsert_params["fecha"] == date(2026, 6, 30)
    assert db.upsert_params["efectivo"] == Decimal("3000")
    assert db.upsert_params["total_efectivo"] == Decimal("3000")
    assert db.upsert_params["nueva_base"] == Decimal("3000")
    assert db.upsert_params["usuario_id"] == 9
    assert "'CREADO'" in db.cash_sum_sql


def test_cash_query_matches_custom_cash_method_names():
    db = _CajaMixedPaymentsDb()

    total = caja_service.load_efectivo_ventas(
        db,
        empresa_id=1,
        sucursal_id=2,
        fecha_operacion=date(2026, 6, 30),
    )

    assert "ILIKE '%efectivo%'" in db.cash_sum_sql
    assert "ILIKE '%efectivo%'" in db.legacy_cash_sum_sql
    assert "COALESCE(p.fecha_aprobacion, p.fecha_pedido)" in db.cash_sum_sql
    assert "COALESCE(p.fecha_aprobacion, p.fecha_pedido)" in db.legacy_cash_sum_sql
    assert "NOT EXISTS" in db.legacy_cash_sum_sql
    assert total == Decimal("5000")


class _ExpenseMutationResult:
    def __init__(self, row=None):
        self.row = row

    def mappings(self):
        return self

    def first(self):
        return self.row

    def one(self):
        return self.row


class _ExpenseMutationDb:
    def __init__(self, row):
        self.row = row
        self.statements = []
        self.committed = False
        self.rolled_back = False

    def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append((sql, params or {}))
        return _ExpenseMutationResult(self.row)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def _expense_row():
    return {
        "id_caja_gasto": 18,
        "empresa_id": 4,
        "sucursal_id": 2,
        "fecha_operacion": date(2026, 11, 11),
        "concepto": "Transporte",
        "descripcion": "Valor corregido",
        "monto": Decimal("25000"),
        "usuario_id": 9,
        "created_at": datetime(2026, 11, 11, 10, 0),
    }


def _mock_expense_dependencies(monkeypatch, refreshed):
    monkeypatch.setattr(contabilidad_router, "assert_same_empresa", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(contabilidad_router, "assert_sucursal_empresa", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(contabilidad_router, "_relation_exists", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(contabilidad_router, "_resolve_usuario_id", lambda *_args, **_kwargs: 9)
    monkeypatch.setattr(
        contabilidad_router.caja_service,
        "refresh_caja_por_gastos",
        lambda _db, **kwargs: refreshed.append(kwargs),
    )
    monkeypatch.setattr(
        contabilidad_router.caja_service,
        "load_gastos_total",
        lambda *_args, **_kwargs: Decimal("25000"),
    )


def test_actualizar_gasto_scopes_update_and_recalculates_cash(monkeypatch):
    refreshed = []
    _mock_expense_dependencies(monkeypatch, refreshed)
    db = _ExpenseMutationDb(_expense_row())
    payload = CajaGastoCreateRequest(
        empresaID=4,
        sucursalID=2,
        fecha="2026-11-11",
        concepto="Transporte",
        descripcion="Valor corregido",
        monto=25000,
        usuarioID=9,
    )

    response = actualizar_gasto_caja(18, payload, db=db, auth=object())

    update_sql, update_params = next(entry for entry in db.statements if "UPDATE petalops.caja_gasto" in entry[0])
    assert "empresa_id = :empresa_id" in update_sql
    assert "sucursal_id = :sucursal_id" in update_sql
    assert update_params["empresa_id"] == 4
    assert update_params["sucursal_id"] == 2
    assert refreshed[0]["fecha_operacion"] == date(2026, 11, 11)
    assert response.item.id == 18
    assert db.committed is True


def test_eliminar_gasto_scopes_delete_and_recalculates_cash(monkeypatch):
    refreshed = []
    _mock_expense_dependencies(monkeypatch, refreshed)
    db = _ExpenseMutationDb(_expense_row())

    response = eliminar_gasto_caja(18, empresa_id=4, sucursal_id=2, db=db, auth=object())

    delete_sql, delete_params = next(entry for entry in db.statements if "DELETE FROM petalops.caja_gasto" in entry[0])
    assert "empresa_id = :empresa_id" in delete_sql
    assert "sucursal_id = :sucursal_id" in delete_sql
    assert delete_params == {"gasto_id": 18, "empresa_id": 4, "sucursal_id": 2}
    assert refreshed[0]["fecha_operacion"] == date(2026, 11, 11)
    assert response.item.id == 18
    assert db.committed is True
