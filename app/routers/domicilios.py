from __future__ import annotations

from app.core.delivery_queries import current_delivery_id, latest_delivery_ids

from app.core.timezone import colombia_now_naive, COLOMBIA_TZ

import json
import re
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4
import os
import shutil
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy import String, and_, bindparam, cast, exists, func, literal_column, null, or_, text, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased

from app.core.logger import get_logger
from app.core.ordering import sort_operativo
from app.core.security import (
    assert_same_empresa,
    get_current_auth_context,
    is_empresa_admin_context,
    is_super_admin_context,
    pwd_context,
    require_module_access,
)
from app.core.timezone import colombia_today
from app.database import get_db
from app.models.barrio import Barrio
from app.models.cliente import Cliente
from app.models.domiciliario import Domiciliario
from app.models.empresa import Empresa
from app.models.empresa_configuracion_asignacion import EmpresaConfiguracionAsignacion
from app.models.entrega import Entrega
from app.models.estadoentrega import EstadoEntrega
from app.models.estadopedido import EstadoPedido
from app.models.pedido import Pedido
from app.models.pedidodetalle import PedidoDetalle
from app.models.producto import Producto
from app.models.produccion import Produccion
from app.models.sucursal import Sucursal
from app.models.zona import Zona
from app.models.rol import Rol
from app.models.usuario import Usuario
from app.schemas.domicilios import (
    AsignarDomiciliarioRequest,
    DomicilioDetailResponse,
    DomicilioNovedadItem,
    DomicilioNovedadesResponse,
    DomicilioEvidenciasResponse,
    DomiciliarioCreateRequest,
    DomiciliarioCreateResponse,
    DomiciliarioDeleteResponse,
    DomiciliarioItem,
    DomiciliarioListResponse,
    DomiciliarioUpdateRequest,
    DomicilioActionResponse,
    DomicilioAuditItem,
    DomicilioAdminItem,
    DomicilioAdminListResponse,
    DomicilioContadoresResponse,
    DomicilioCourierCard,
    DomicilioCourierListResponse,
    DomicilioMetricasItem,
    DomicilioMetricasNovedadDetalle,
    DomicilioMetricasResponse,
    DomicilioMetricasResumen,
    DomicilioTrazabilidadCorreccionRequest,
    DomicilioTrazabilidadCorreccionResponse,
    PedidoAsignadoResponse,
    PedidoDisponibleItem,
    ESTADO_ASIGNADO,
    ESTADO_EN_RUTA,
    ESTADO_ENTREGADO,
    ESTADO_NO_ENTREGADO,
    ESTADO_PENDIENTE,
    MarcarEnRutaRequest,
    MarcarNoEntregadoRequest,
    OrderItemDetail,
    TomarEntregaRequest,
)
from app.services import domicilio_service, produccion_service, whatsapp_service

router = APIRouter(
    prefix="/domicilios",
    tags=["Domicilios"],
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
domicilios_logger = get_logger("domicilios")


def _estado_produccion_delivery() -> str:
    return produccion_service.ESTADO_PARA_ENTREGA


def _pedido_producciones_para_entrega_condition(pedido_model, estado_para_entrega: int):
    produccion_any = aliased(Produccion)
    produccion_not_ready = aliased(Produccion)
    return and_(
        exists().where(
            and_(
                produccion_any.empresaID == pedido_model.empresaID,
                produccion_any.pedidoID == pedido_model.idPedido,
            )
        ),
        ~exists().where(
            and_(
                produccion_not_ready.empresaID == pedido_model.empresaID,
                produccion_not_ready.pedidoID == pedido_model.idPedido,
                or_(
                    produccion_not_ready.estado == None,
                    produccion_not_ready.estado != int(estado_para_entrega),
                ),
            )
        ),
    )


def _pedido_producciones_para_entrega_sql(alias_pedido: str = "p") -> str:
    return f"""
        AND EXISTS (
            SELECT 1
            FROM petalops.produccion pr_any
            WHERE pr_any.empresa_id = e.empresa_id
              AND pr_any.pedido_id = {alias_pedido}.id_pedido
        )
        AND NOT EXISTS (
            SELECT 1
            FROM petalops.produccion pr_pending
            WHERE pr_pending.empresa_id = e.empresa_id
              AND pr_pending.pedido_id = {alias_pedido}.id_pedido
              AND pr_pending.estado_produccion_id IS DISTINCT FROM :estado_para_entrega
        )
    """


def _activo_truthy(column):
    return func.lower(cast(column, String)).in_(["true", "t", "1"])


def _store_pickup_norm_expr(column):
    return func.lower(
        func.replace(
            func.replace(func.coalesce(column, ""), "-", "_"),
            " ",
            "_",
        )
    )


def _not_store_pickup_condition(entrega_actual):
    return and_(
        _store_pickup_norm_expr(entrega_actual.tipoEntrega).notin_(domicilio_service.STORE_PICKUP_TIPO_ENTREGA_VALUES),
        _store_pickup_norm_expr(entrega_actual.direccion).notin_(domicilio_service.STORE_PICKUP_TIPO_ENTREGA_VALUES),
        _store_pickup_norm_expr(entrega_actual.barrioNombre).notin_(domicilio_service.STORE_PICKUP_TIPO_ENTREGA_VALUES),
    )


def _not_store_pickup_sql(alias: str = "e") -> str:
    values = ", ".join(f"'{value}'" for value in sorted(domicilio_service.STORE_PICKUP_TIPO_ENTREGA_VALUES))
    return f"""
        AND lower(replace(replace(coalesce({alias}.tipoentrega, ''), '-', '_'), ' ', '_')) NOT IN ({values})
        AND lower(replace(replace(coalesce({alias}.direccion, ''), '-', '_'), ' ', '_')) NOT IN ({values})
        AND lower(replace(replace(coalesce({alias}.barrionombre, ''), '-', '_'), ' ', '_')) NOT IN ({values})
    """


def _err(code: str, message: str, status_code: int = 400) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "module": "domicilios"},
    )


def _assert_sucursal_empresa(db: Session, empresa_id: int, sucursal_id: int | None):
    if sucursal_id is None:
        return
    sucursal = db.query(Sucursal).filter(
        Sucursal.idSucursal == int(sucursal_id),
        Sucursal.empresaID == int(empresa_id),
    ).first()
    if sucursal is None:
        raise _err("DOMICILIO_SCOPE_INVALID", "Sucursal invalida para la empresa", status_code=403)


def _domiciliario_id_for_auth(db: Session, auth) -> int | None:
    return domicilio_service.find_domiciliario_id_for_user(db, auth)


def _assert_auth_domiciliario(db: Session, auth) -> int:
    domic_id = _domiciliario_id_for_auth(db, auth)
    if domic_id is None:
        raise _err(
            "DOMICILIO_USER_NOT_LINKED",
            "No se pudo resolver el domiciliario para el usuario autenticado",
            status_code=403,
        )
    return domic_id


def _actor_can_override_delivery(auth) -> bool:
    if is_super_admin_context(auth) or is_empresa_admin_context(auth):
        return True
    return (
        "domicilios" in getattr(auth, "modulosActivosPlan", set())
        and auth.can("domicilios", "puedeVer")
    )


def _assert_role_domiciliario(auth):
    rol = str(getattr(auth, "rol", "") or "").strip().lower().replace(" ", "_")
    if rol != "domiciliario":
        raise _err(
            "DOMICILIO_ROLE_REQUIRED",
            "Solo usuarios con rol DOMICILIARIO pueden autoasignarse pedidos",
            status_code=403,
        )


def _estado_api(entrega: Entrega) -> str:
    estado = domicilio_service.estado_norm(entrega.estadoEntregaID)
    if estado == ESTADO_PENDIENTE:
        return "SIN_ASIGNAR"
    if estado == ESTADO_ASIGNADO:
        return "ASIGNADO"
    if estado == ESTADO_EN_RUTA:
        return "EN_CAMINO"
    if estado == ESTADO_ENTREGADO:
        return "ENTREGADO"
    if estado == ESTADO_NO_ENTREGADO:
        return "NO_ENTREGADO"
    return estado.upper()


def _numero_pedido_api(pedido: Pedido) -> str:
    if pedido.codigoPedido:
        return str(pedido.codigoPedido)
    if pedido.numeroPedido is not None:
        return str(pedido.numeroPedido)
    return str(pedido.idPedido)


def _fecha_entrega_programada(entrega: Entrega) -> datetime | None:
    return entrega.reprogramadaPara or entrega.fechaEntregaProgramada or entrega.fechaEntrega


def _hora_entrega_hhmm(entrega: Entrega) -> str | None:
    rango_hora = str(entrega.rangoHora or "").strip()
    match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", rango_hora)
    if match:
        return f"{int(match.group(1)):02d}:{match.group(2)}"
    if rango_hora:
        return rango_hora

    fecha_programada = _fecha_entrega_programada(entrega)
    if fecha_programada:
        return fecha_programada.strftime("%H:%M")

    return None


def _location_payload(entrega: Entrega, barrio: Barrio | None = None, zona: Zona | None = None) -> dict:
    barrio_id = getattr(barrio, "idBarrio", None)
    if barrio_id is None:
        barrio_id = getattr(entrega, "barrioID", None)

    nombre_barrio = getattr(barrio, "nombreBarrio", None) or getattr(entrega, "barrioNombre", None)
    nombre_barrio = str(nombre_barrio).strip() if nombre_barrio else None

    zona_id = getattr(zona, "idZona", None)
    if zona_id is None:
        zona_id = getattr(barrio, "zonaID", None)

    nombre_zona = getattr(zona, "nombreZona", None)
    nombre_zona = str(nombre_zona).strip() if nombre_zona else None

    return {
        "barrioId": int(barrio_id) if barrio_id is not None else None,
        "nombreBarrio": nombre_barrio,
        "barrio": nombre_barrio,
        "zonaId": int(zona_id) if zona_id is not None else None,
        "nombreZona": nombre_zona,
        "zona": nombre_zona,
    }


def _with_location_joins(query, entrega_actual, pedido_model):
    barrio_by_id = and_(
        entrega_actual.barrioID != None,
        Barrio.empresaID == entrega_actual.empresaID,
        Barrio.idBarrio == entrega_actual.barrioID,
    )
    barrio_by_name = and_(
        entrega_actual.barrioID == None,
        Barrio.empresaID == entrega_actual.empresaID,
        func.lower(Barrio.nombreBarrio) == func.lower(entrega_actual.barrioNombre),
        or_(
            Barrio.sucursalID == None,
            Barrio.sucursalID == func.coalesce(entrega_actual.sucursalID, pedido_model.sucursalID),
        ),
    )
    barrio_match = or_(barrio_by_id, barrio_by_name)
    return query.outerjoin(Barrio, barrio_match)


def _unpack_delivery_row(row):
    if len(row) == 6:
        return row
    entrega, pedido, cliente, produccion = row
    return entrega, pedido, cliente, produccion, None, None


def _clean_product_summary(value: str | None) -> str | None:
    summary = str(value or "").strip()
    if not summary:
        return None
    if summary.lower().startswith("pedido "):
        return None
    return summary


def _build_pedido_disponible_item(
    entrega: Entrega,
    pedido: Pedido,
    cliente: Cliente | None,
    produccion: Produccion | None,
    barrio: Barrio | None = None,
    zona: Zona | None = None,
    arreglo: str | None = None,
    productos: list[str] | None = None,
    image_url: str | None = None,
) -> PedidoDisponibleItem:
    arreglo = _clean_product_summary(arreglo)
    return PedidoDisponibleItem(
        id=int(pedido.idPedido),
        numeroPedido=_numero_pedido_api(pedido),
        codigoPedido=(str(pedido.codigoPedido).strip() if pedido.codigoPedido else None),
        arreglo=arreglo,
        nombreArreglo=arreglo,
        producto=arreglo,
        productos=productos or [],
        imageUrl=image_url,
        imagenUrl=image_url,
        imagenProductoUrl=image_url,
        cliente=str((cliente.nombreCompleto if cliente else None) or "Cliente"),
        direccion=(str(entrega.direccion).strip() if entrega.direccion else None),
        horaEntrega=_hora_entrega_hhmm(entrega),
        fechaEntregaProgramada=_fecha_entrega_programada(entrega),
        **_location_payload(entrega, barrio, zona),
        estado=_estado_api(entrega),
        estadoProduccion=_estado_produccion_delivery(),
        estado_produccion=_estado_produccion_delivery(),
        prioridad=(str(produccion.prioridad or "") if produccion and produccion.prioridad else None),
    )


def _ensure_domicilio_auditoria_table(db: Session):
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS petalops.domicilio_auditoria (
              id_audit BIGSERIAL PRIMARY KEY,
              empresa_id BIGINT NOT NULL,
              sucursal_id BIGINT,
              pedido_id BIGINT NOT NULL,
              entrega_id BIGINT NOT NULL,
              actor_user_id BIGINT,
              actor_login VARCHAR(120) NOT NULL,
              domiciliario_id BIGINT,
              accion VARCHAR(60) NOT NULL,
              estado_anterior VARCHAR(40),
              estado_nuevo VARCHAR(40),
              detalle_json TEXT,
              created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
    )
    db.execute(text("CREATE INDEX IF NOT EXISTS idx_domicilio_auditoria_empresa_fecha ON petalops.domicilio_auditoria (empresa_id, created_at DESC);"))
    db.execute(text("CREATE INDEX IF NOT EXISTS idx_domicilio_auditoria_pedido ON petalops.domicilio_auditoria (empresa_id, pedido_id);"))


def _audit_domicilio_action(
    db: Session,
    auth,
    entrega: Entrega,
    accion: str,
    estado_anterior: str | None,
    estado_nuevo: str | None,
    extra: dict | None = None,
):
    _ensure_domicilio_auditoria_table(db)
    db.execute(
        text(
            """
            INSERT INTO petalops.domicilio_auditoria (
                empresa_id,
                sucursal_id,
                pedido_id,
                entrega_id,
                actor_user_id,
                actor_login,
                domiciliario_id,
                accion,
                estado_anterior,
                estado_nuevo,
                detalle_json,
                created_at
            )
            VALUES (
                :empresa_id,
                :sucursal_id,
                :pedido_id,
                :entrega_id,
                :actor_user_id,
                :actor_login,
                :domiciliario_id,
                :accion,
                :estado_anterior,
                :estado_nuevo,
                :detalle_json,
                :created_at
            )
            """
        ),
        {
            "empresa_id": int(entrega.empresaID),
            "sucursal_id": (int(entrega.sucursalID) if entrega.sucursalID is not None else None),
            "pedido_id": int(entrega.pedidoID),
            "entrega_id": int(entrega.idEntrega),
            "actor_user_id": getattr(auth, "userID", None),
            "actor_login": str(getattr(auth, "login", None) or getattr(auth, "nombre", None) or "system"),
            "domiciliario_id": (int(entrega.domiciliarioID) if entrega.domiciliarioID is not None else None),
            "accion": accion,
            "estado_anterior": estado_anterior,
            "estado_nuevo": estado_nuevo,
            "detalle_json": json.dumps(extra or {}, ensure_ascii=True),
            "created_at": colombia_now_naive(),
        },
    )


def _parse_audit_detail(value) -> dict | None:
    if not value:
        return None
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _domicilio_auditoria(db: Session, entrega: Entrega) -> list[DomicilioAuditItem]:
    _ensure_domicilio_auditoria_table(db)
    rows = db.execute(
        text(
            """
            SELECT
                accion,
                estado_anterior,
                estado_nuevo,
                actor_user_id,
                actor_login,
                domiciliario_id,
                detalle_json,
                created_at
            FROM petalops.domicilio_auditoria
            WHERE empresa_id = :empresa_id
              AND pedido_id = :pedido_id
            ORDER BY created_at ASC, id_audit ASC
            """
        ),
        {
            "empresa_id": int(entrega.empresaID),
            "pedido_id": int(entrega.pedidoID),
            "entrega_id": int(entrega.idEntrega),
        },
    ).mappings().all()

    return [
        DomicilioAuditItem(
            accion=str(row.get("accion") or ""),
            estadoAnterior=(str(row.get("estado_anterior")).strip() if row.get("estado_anterior") else None),
            estadoNuevo=(str(row.get("estado_nuevo")).strip() if row.get("estado_nuevo") else None),
            actorUserID=(int(row["actor_user_id"]) if row.get("actor_user_id") is not None else None),
            actorLogin=(str(row.get("actor_login")).strip() if row.get("actor_login") else None),
            domiciliarioID=(int(row["domiciliario_id"]) if row.get("domiciliario_id") is not None else None),
            detalle=_parse_audit_detail(row.get("detalle_json")),
            createdAt=row.get("created_at"),
        )
        for row in rows
        if row.get("created_at") is not None
    ]


def _novedad_audit_summary(
    auditoria: list[DomicilioAuditItem],
    entrega: Entrega,
) -> dict:
    def norm(value: str | None) -> str:
        return str(value or "").strip().lower().replace("_", "").replace(" ", "")

    novedad_event = None
    novedad_index = -1
    for index, item in enumerate(auditoria):
        accion = norm(item.accion)
        estado_nuevo = norm(item.estadoNuevo)
        if estado_nuevo == norm(ESTADO_NO_ENTREGADO) or accion in {"noentregado", "marcarnoentregado"}:
            novedad_event = item
            novedad_index = index

    resolution_event = None
    if novedad_event:
        for item in auditoria[novedad_index + 1:]:
            accion = norm(item.accion)
            estado_nuevo = norm(item.estadoNuevo)
            if accion in {"resolvernovedad", "entregado", "devolucion", "reintentoasignado"}:
                resolution_event = item
                break

    detalle_novedad = novedad_event.detalle if novedad_event else None
    detalle_resolucion = resolution_event.detalle if resolution_event else None
    motivo = (
        (detalle_novedad or {}).get("motivo")
        or getattr(entrega, "motivoNoEntregado", None)
    )
    resolucion = None
    if resolution_event:
        resolucion = (
            (detalle_resolucion or {}).get("solucion")
            or (detalle_resolucion or {}).get("observaciones")
            or resolution_event.accion
        )

    return {
        "novedad": (str(motivo).strip() if motivo else None),
        "novedadRegistradaEn": (novedad_event.createdAt if novedad_event else None),
        "novedadRegistradaPor": (novedad_event.actorLogin if novedad_event else None),
        "resolucion": (str(resolucion).strip() if resolucion else None),
        "resueltaEn": (resolution_event.createdAt if resolution_event else None),
        "resueltaPor": (resolution_event.actorLogin if resolution_event else None),
    }


def _latest_entrega_id_subquery(db: Session, empresa_id: int):
    return latest_delivery_ids(db, empresa_id)


def _locked_current_entrega(db: Session, empresa_id: int, entrega_id: int) -> Entrega:
    entrega = (
        db.query(Entrega)
        .filter(
            Entrega.idEntrega == int(entrega_id),
            Entrega.empresaID == int(empresa_id),
        )
        .with_for_update()
        .first()
    )
    if not entrega:
        raise _err("DOMICILIO_NOT_FOUND", "Entrega no encontrada", status_code=404)

    current_entrega = (
        db.query(Entrega)
        .filter(
            Entrega.empresaID == int(empresa_id),
            Entrega.pedidoID == int(entrega.pedidoID),
        )
        .order_by(Entrega.intentoNumero.desc(), Entrega.idEntrega.desc())
        .with_for_update()
        .first()
    )
    if not current_entrega or int(current_entrega.idEntrega) != int(entrega.idEntrega):
        raise _err(
            "DOMICILIO_STALE_ATTEMPT",
            "La entrega ya no es el intento vigente del pedido",
            status_code=409,
        )
    return current_entrega


def _assert_entrega_actor_scope(entrega: Entrega, auth, db: Session):
    if _actor_can_override_delivery(auth):
        return

    actor_domiciliario_id = _domiciliario_id_for_auth(db, auth)
    if actor_domiciliario_id is None:
        if str(getattr(auth, "rol", "")).strip().lower() == "domiciliario":
            raise _err("DOMICILIO_USER_NOT_LINKED", "Domiciliario no identificado", status_code=403)
        return

    if entrega.domiciliarioID is None or int(entrega.domiciliarioID) != int(actor_domiciliario_id):
        raise _err(
            "DOMICILIO_NOT_ASSIGNED_TO_ACTOR",
            "La entrega no está asignada al domiciliario autenticado",
            status_code=403,
        )


def _save_upload_file(upload: UploadFile | None) -> str | None:
    if not upload or not upload.filename:
        return None

    root = Path(os.getenv("DOMICILIO_UPLOAD_ROOT", "uploads"))
    root.mkdir(parents=True, exist_ok=True)
    extension = Path(upload.filename).suffix or ""
    target = root / f"{uuid4().hex}{extension}"
    with target.open("wb") as buffer:
        shutil.copyfileobj(upload.file, buffer)

    base_url = os.getenv("DOMICILIO_UPLOAD_BASE_URL")
    if base_url:
        return f"{base_url.rstrip('/')}/{target.name}"
    return str(target.resolve())


def _build_courier_card(
    entrega: Entrega,
    pedido: Pedido,
    cliente: Cliente | None,
    produccion: Produccion | None,
    barrio: Barrio | None = None,
    zona: Zona | None = None,
    distancia_km: float | None = None,
    image_url: str | None = None,
    arreglo: str | None = None,
    productos: list[str] | None = None,
) -> DomicilioCourierCard:
    arreglo = _clean_product_summary(arreglo)
    lat_destino, lng_destino = domicilio_service.payload_destino_lat_lng(entrega)
    lat, lng = domicilio_service.payload_lat_lng(entrega)
    return DomicilioCourierCard(
        idEntrega=int(entrega.idEntrega),
        pedidoID=int(entrega.pedidoID),
        numeroPedido=_numero_pedido_api(pedido),
        codigoPedido=(str(pedido.codigoPedido) if pedido.codigoPedido else None),
        arreglo=arreglo,
        nombreArreglo=arreglo,
        producto=arreglo,
        productos=productos or [],
        imageUrl=image_url,
        imagenUrl=image_url,
        imagenProductoUrl=image_url,
        cliente=(str(cliente.nombreCompleto or "Cliente") if cliente else None),
        destinatario=str(entrega.destinatario or "") or None,
        direccion=str(entrega.direccion or "") or None,
        **_location_payload(entrega, barrio, zona),
        telefonoDestino=str(entrega.telefonoDestino or "") or None,
        mensaje=str(entrega.mensaje or "") or None,
        observacion=(str(entrega.observacionGeneral or entrega.observaciones or "").strip() or None),
        estado=domicilio_service.estado_norm(entrega.estadoEntregaID),
        estadoProduccion=_estado_produccion_delivery(),
        estado_produccion=_estado_produccion_delivery(),
        horaEntrega=str(entrega.rangoHora or "") or None,
        fechaEntregaProgramada=_fecha_entrega_programada(entrega),
        prioridad=(str(produccion.prioridad or "") if produccion and produccion.prioridad else None),
        latitudDestino=lat_destino,
        longitudDestino=lng_destino,
        latitudEntrega=lat,
        longitudEntrega=lng,
        distanciaKm=distancia_km,
    )


def _mostrar_codigo_catalogo(db: Session, empresa_id: int) -> bool:
    """Config real por empresa (ver sql/alter_empresa_mostrar_codigo_catalogo.sql).
    Si la migracion aun no corrio en esta BD, mantiene el comportamiento legado (solo Flora)."""
    column_exists = db.execute(
        text(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'petalops' AND table_name = 'empresa' AND column_name = 'mostrar_codigo_catalogo'
            LIMIT 1
            """
        )
    ).first()
    if not column_exists:
        return int(empresa_id) == 3
    row = db.execute(
        text("SELECT mostrar_codigo_catalogo FROM petalops.empresa WHERE id_empresa = :empresa_id"),
        {"empresa_id": int(empresa_id)},
    ).first()
    return bool(row[0]) if row and row[0] is not None else False


def _visible_product_code(codigo_producto: str | None, codigo_catalogo: str | None, mostrar_codigo_catalogo: bool) -> str | None:
    catalog_code = str(codigo_catalogo or "").strip() or None
    product_code = str(codigo_producto or "").strip() or None
    if mostrar_codigo_catalogo and catalog_code:
        return catalog_code
    return product_code


def _product_label(
    nombre: str | None,
    cantidad,
    codigo_producto: str | None = None,
    codigo_catalogo: str | None = None,
    mostrar_codigo_catalogo: bool = False,
) -> str | None:
    nombre_limpio = str(nombre or "").strip()
    if not nombre_limpio:
        return None

    codigo = _visible_product_code(codigo_producto, codigo_catalogo, mostrar_codigo_catalogo)
    product_text = f"{codigo} - {nombre_limpio}" if codigo else nombre_limpio

    try:
        qty = float(cantidad or 0)
    except (TypeError, ValueError):
        qty = 0

    if qty > 1:
        qty_text = str(int(qty)) if qty.is_integer() else str(qty)
        return f"{qty_text} x {product_text}"
    return product_text


def _pedido_product_payload_map(
    db: Session,
    empresa_id: int,
    pedido_ids: list[int],
    detalle_id_to_pedido_id: dict[int, int] | None = None,
) -> dict[int, dict]:
    detalle_id_to_pedido_id = detalle_id_to_pedido_id or {}
    if not pedido_ids and not detalle_id_to_pedido_id:
        return {}

    query = text(
        """
        SELECT
            pd.id_pedido_detalle,
            pd.pedido_id,
            p.codigo_producto,
            p.codigo_catalogo,
            p.nombre_producto,
            pd.cantidad
        FROM petalops.pedido_detalle pd
        LEFT JOIN petalops.producto p
          ON p.id_producto = pd.producto_id AND p.empresa_id = pd.empresa_id
        WHERE pd.empresa_id = :empresa_id
          AND (pd.pedido_id IN :pedido_ids OR pd.id_pedido_detalle IN :detalle_ids)
        ORDER BY pd.pedido_id ASC, pd.id_pedido_detalle ASC
        """
    ).bindparams(
        bindparam("pedido_ids", expanding=True),
        bindparam("detalle_ids", expanding=True),
    )
    rows = db.execute(
        query,
        {
            "empresa_id": int(empresa_id),
            "pedido_ids": [int(pedido_id) for pedido_id in pedido_ids] or [-1],
            "detalle_ids": list(detalle_id_to_pedido_id.keys()) or [-1],
        },
    ).all()

    mostrar_codigo_catalogo = _mostrar_codigo_catalogo(db, empresa_id)
    payload_by_pedido: dict[int, dict] = {}
    for (
        detalle_id,
        pedido_id,
        codigo_producto,
        codigo_catalogo,
        nombre_producto,
        cantidad,
    ) in rows:
        pedido_id_value = pedido_id
        if pedido_id_value is None and detalle_id is not None:
            pedido_id_value = detalle_id_to_pedido_id.get(int(detalle_id))
        if pedido_id_value is None:
            continue

        pedido_id_int = int(pedido_id_value)
        payload = payload_by_pedido.setdefault(
            pedido_id_int,
            {"productos": [], "arreglo": None, "imageUrl": None},
        )
        label = _product_label(
            nombre_producto,
            cantidad,
            codigo_producto=codigo_producto,
            codigo_catalogo=codigo_catalogo,
            mostrar_codigo_catalogo=mostrar_codigo_catalogo,
        )
        if label:
            payload["productos"].append(label)

    try:
        image_query = text(
            """
            SELECT
                pd.id_pedido_detalle,
                pd.pedido_id,
                ps.imagen_url
            FROM petalops.pedido_detalle pd
            JOIN petalops.producto_sucursal ps
              ON ps.producto_id = pd.producto_id
             AND ps.sucursal_id = pd.sucursal_id
             AND EXISTS (SELECT 1 FROM petalops.producto p WHERE p.id_producto = pd.producto_id AND p.empresa_id = pd.empresa_id)
            WHERE pd.empresa_id = :empresa_id
              AND EXISTS (SELECT 1 FROM petalops.sucursal s WHERE s.id_sucursal = ps.sucursal_id AND s.empresa_id = pd.empresa_id)
              AND (pd.pedido_id IN :pedido_ids OR pd.id_pedido_detalle IN :detalle_ids)
              AND ps.imagen_url IS NOT NULL
            ORDER BY pd.pedido_id ASC, pd.id_pedido_detalle ASC
            """
        ).bindparams(
            bindparam("pedido_ids", expanding=True),
            bindparam("detalle_ids", expanding=True),
        )
        image_rows = db.execute(
            image_query,
            {
                "empresa_id": int(empresa_id),
                "pedido_ids": [int(pedido_id) for pedido_id in pedido_ids] or [-1],
                "detalle_ids": list(detalle_id_to_pedido_id.keys()) or [-1],
            },
        ).all()
        for detalle_id, pedido_id, image_url in image_rows:
            pedido_id_value = pedido_id
            if pedido_id_value is None and detalle_id is not None:
                pedido_id_value = detalle_id_to_pedido_id.get(int(detalle_id))
            if pedido_id_value is None or not image_url:
                continue
            payload = payload_by_pedido.setdefault(
                int(pedido_id_value),
                {"productos": [], "arreglo": None, "imageUrl": None},
            )
            if not payload["imageUrl"]:
                payload["imageUrl"] = str(image_url)
    except SQLAlchemyError:
        domicilios_logger.error("No fue posible enriquecer domicilios con imagen de producto. empresa_id=%s", empresa_id, exc_info=True)

    for payload in payload_by_pedido.values():
        payload["arreglo"] = ", ".join(payload["productos"]) if payload["productos"] else None
    return payload_by_pedido


def _build_courier_cards_with_images(
    db: Session,
    empresa_id: int,
    rows,
) -> list[DomicilioCourierCard]:
    unpacked_rows = [_unpack_delivery_row(row) for row in rows]
    detalle_id_to_pedido_id = {
        int(produccion.pedidoDetalleID): int(pedido.idPedido)
        for _entrega, pedido, _cliente, produccion, _barrio, _zona in unpacked_rows
        if produccion and getattr(produccion, "pedidoDetalleID", None) is not None
    }
    try:
        product_by_pedido = _pedido_product_payload_map(
            db,
            empresa_id,
            [int(pedido.idPedido) for _entrega, pedido, _cliente, _produccion, _barrio, _zona in unpacked_rows],
            detalle_id_to_pedido_id=detalle_id_to_pedido_id,
        )
    except SQLAlchemyError:
        domicilios_logger.error("No fue posible enriquecer domicilios con productos. empresa_id=%s", empresa_id, exc_info=True)
        product_by_pedido = {}
    items: list[DomicilioCourierCard] = []
    for entrega, pedido, cliente, produccion, barrio, zona in unpacked_rows:
        product_payload = product_by_pedido.get(int(pedido.idPedido), {})
        items.append(_build_courier_card(
            entrega,
            pedido,
            cliente,
            produccion,
            barrio,
            zona,
            image_url=product_payload.get("imageUrl"),
            arreglo=product_payload.get("arreglo"),
            productos=product_payload.get("productos") or [],
        ))
    return items


def _build_mis_entregas_query(
    db: Session,
    empresa_id: int,
    sucursal_id: int | None,
    domiciliario_id: int,
    fecha: date,
):
    start = datetime.combine(fecha, datetime.min.time())
    end = datetime.combine(fecha, datetime.max.time())
    estado_para_entrega = produccion_service.estado_produccion_id(db, produccion_service.ESTADO_PARA_ENTREGA)
    latest_entrega_sq = _latest_entrega_id_subquery(db, empresa_id)
    entrega_actual = aliased(Entrega)

    q = (
        db.query(entrega_actual, Pedido, Cliente, Produccion, Barrio, null().label("zona"))
        .join(latest_entrega_sq, latest_entrega_sq.c.entrega_id == entrega_actual.idEntrega)
        .join(Pedido, and_(Pedido.idPedido == entrega_actual.pedidoID, Pedido.empresaID == entrega_actual.empresaID))
        .join(Cliente, and_(Cliente.idCliente == Pedido.clienteID, Cliente.empresaID == Pedido.empresaID))
        .join(Produccion, and_(Produccion.idProduccion == entrega_actual.produccionID, Produccion.empresaID == entrega_actual.empresaID))
        .filter(
            entrega_actual.empresaID == int(empresa_id),
            entrega_actual.domiciliarioID == int(domiciliario_id),
            func.coalesce(
                entrega_actual.reprogramadaPara,
                entrega_actual.fechaEntregaProgramada,
                entrega_actual.fechaEntrega,
            ).between(start, end),
            entrega_actual.estadoEntregaID.in_(
                [
                    domicilio_service.resolve_estado_entrega_id(db, ESTADO_ASIGNADO),
                    domicilio_service.resolve_estado_entrega_id(db, ESTADO_EN_RUTA),
                ]
            ),
            Produccion.estado == estado_para_entrega,
            _pedido_producciones_para_entrega_condition(Pedido, estado_para_entrega),
            _not_store_pickup_condition(entrega_actual),
        )
        .order_by(
            func.coalesce(
                entrega_actual.reprogramadaPara,
                entrega_actual.fechaEntregaProgramada,
                entrega_actual.fechaEntrega,
            ).asc()
        )
    )

    q = _with_location_joins(q, entrega_actual, Pedido)

    if sucursal_id is not None:
        q = q.filter(func.coalesce(entrega_actual.sucursalID, Pedido.sucursalID) == int(sucursal_id))

    return q


def _build_pedidos_disponibles_query(
    db: Session,
    empresa_id: int,
    sucursal_id: int | None,
    domiciliario_id: int,
    fecha: date,
):
    start = datetime.combine(fecha, datetime.min.time())
    end = datetime.combine(fecha, datetime.max.time())
    estado_para_entrega = produccion_service.estado_produccion_id(db, produccion_service.ESTADO_PARA_ENTREGA)
    latest_entrega_sq = _latest_entrega_id_subquery(db, empresa_id)
    entrega_actual = aliased(Entrega)
    estado_pendiente_id = domicilio_service.resolve_estado_entrega_id(db, ESTADO_PENDIENTE)
    estado_no_entregado_id = domicilio_service.resolve_estado_entrega_id(db, ESTADO_NO_ENTREGADO)

    q = (
        db.query(entrega_actual, Pedido, Cliente, Produccion, Barrio, null().label("zona"))
        .join(latest_entrega_sq, latest_entrega_sq.c.entrega_id == entrega_actual.idEntrega)
        .join(Pedido, and_(Pedido.idPedido == entrega_actual.pedidoID, Pedido.empresaID == entrega_actual.empresaID))
        .join(Cliente, and_(Cliente.idCliente == Pedido.clienteID, Cliente.empresaID == Pedido.empresaID))
        .join(Produccion, and_(Produccion.idProduccion == entrega_actual.produccionID, Produccion.empresaID == entrega_actual.empresaID))
        .filter(
            entrega_actual.empresaID == int(empresa_id),
            func.coalesce(
                entrega_actual.reprogramadaPara,
                entrega_actual.fechaEntregaProgramada,
                entrega_actual.fechaEntrega,
            ).between(start, end),
            entrega_actual.estadoEntregaID.in_([estado_pendiente_id, estado_no_entregado_id]),
            Produccion.estado == estado_para_entrega,
            _pedido_producciones_para_entrega_condition(Pedido, estado_para_entrega),
            or_(
                entrega_actual.estadoEntregaID == estado_no_entregado_id,
                entrega_actual.domiciliarioID == None,
                entrega_actual.domiciliarioID == int(domiciliario_id),
            ),
            _not_store_pickup_condition(entrega_actual),
        )
    )

    q = _with_location_joins(q, entrega_actual, Pedido)

    if sucursal_id is not None:
        q = q.filter(func.coalesce(entrega_actual.sucursalID, Pedido.sucursalID) == int(sucursal_id))

    return q.order_by(
        func.coalesce(
            entrega_actual.reprogramadaPara,
            entrega_actual.fechaEntregaProgramada,
            entrega_actual.fechaEntrega,
        ).asc()
    )


def _build_pedidos_sin_asignar_query(
    db: Session,
    empresa_id: int,
    sucursal_id: int | None,
    fecha_desde: datetime,
    fecha_hasta: datetime,
    include_location: bool = True,
):
    estado_para_entrega = produccion_service.estado_produccion_id(db, produccion_service.ESTADO_PARA_ENTREGA)
    estado_pendiente_id = domicilio_service.resolve_estado_entrega_id(db, ESTADO_PENDIENTE)
    latest_entrega_sq = _latest_entrega_id_subquery(db, empresa_id)
    entrega_actual = aliased(Entrega)

    q = (
        db.query(entrega_actual, Pedido, Cliente, Produccion, Barrio, null().label("zona"))
        .join(latest_entrega_sq, latest_entrega_sq.c.entrega_id == entrega_actual.idEntrega)
        .join(Pedido, and_(Pedido.idPedido == entrega_actual.pedidoID, Pedido.empresaID == entrega_actual.empresaID))
        .join(Cliente, and_(Cliente.idCliente == Pedido.clienteID, Cliente.empresaID == Pedido.empresaID))
        .join(Produccion, and_(Produccion.idProduccion == entrega_actual.produccionID, Produccion.empresaID == entrega_actual.empresaID))
        .filter(
            entrega_actual.empresaID == int(empresa_id),
            entrega_actual.domiciliarioID == None,
            entrega_actual.estadoEntregaID == estado_pendiente_id,
            Produccion.estado == estado_para_entrega,
            _pedido_producciones_para_entrega_condition(Pedido, estado_para_entrega),
            func.coalesce(
                entrega_actual.reprogramadaPara,
                entrega_actual.fechaEntregaProgramada,
                entrega_actual.fechaEntrega,
            ).between(fecha_desde, fecha_hasta),
            _not_store_pickup_condition(entrega_actual),
        )
    )

    if include_location:
        q = _with_location_joins(q, entrega_actual, Pedido)

    if sucursal_id is not None:
        q = q.filter(func.coalesce(entrega_actual.sucursalID, Pedido.sucursalID) == int(sucursal_id))

    return q.order_by(
        func.coalesce(
            entrega_actual.reprogramadaPara,
            entrega_actual.fechaEntregaProgramada,
            entrega_actual.fechaEntrega,
        ).asc(),
        entrega_actual.idEntrega.asc(),
    )


def _fecha_rango(fecha: date | None, fecha_desde: date | None, fecha_hasta: date | None) -> tuple[datetime, datetime]:
    if fecha is not None:
        return datetime.combine(fecha, datetime.min.time()), datetime.combine(fecha, datetime.max.time())

    start_date = fecha_desde or colombia_today()
    end_date = fecha_hasta or start_date
    return datetime.combine(start_date, datetime.min.time()), datetime.combine(end_date, datetime.max.time())


def _listar_pedidos_disponibles_api_rows(
    db: Session,
    empresa_id: int,
    sucursal_id: int | None,
    fecha_desde: datetime,
    fecha_hasta: datetime,
    page: int,
    page_size: int,
) -> list[PedidoDisponibleItem]:
    mostrar_codigo_catalogo = _mostrar_codigo_catalogo(db, empresa_id)
    estado_para_entrega = produccion_service.estado_produccion_id(db, produccion_service.ESTADO_PARA_ENTREGA)
    estado_pendiente_id = domicilio_service.resolve_estado_entrega_id(db, ESTADO_PENDIENTE)

    query = text(
        f"""
        WITH ranked_entrega AS (
            SELECT pedido_id, id_entrega,
                   ROW_NUMBER() OVER (PARTITION BY empresa_id, pedido_id
                     ORDER BY intentonumero DESC NULLS LAST, id_entrega DESC) AS position
            FROM petalops.entrega
            WHERE empresa_id = :empresa_id
        ),
        latest_entrega AS (
            SELECT pedido_id, id_entrega AS entrega_id
            FROM ranked_entrega WHERE position = 1
        ),
        base AS (
            SELECT
                e.id_entrega,
                e.produccionid,
                e.pedido_id,
                e.empresa_id,
                COALESCE(e.sucursalid, p.sucursal_id) AS sucursal_id,
                e.destinatario,
                e.telefonodestino,
                e.direccion,
                e.barrioid,
                e.barrionombre,
                e.rangohora,
                e.mensaje,
                COALESCE(e.observaciongeneral, e.observaciones) AS observacion,
                e.latituddestino,
                e.longituddestino,
                COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega) AS fecha_programada,
                p.numero_pedido,
                p.codigo_pedido,
                c.nombre_completo AS cliente,
                pr.pedido_detalle_id,
                pr.prioridad,
                b.id_barrio,
                b.nombre_barrio,
                b.zona_id,
                z.nombre_zona
            FROM petalops.entrega e
            JOIN latest_entrega le ON le.entrega_id = e.id_entrega
            JOIN petalops.pedido p ON p.id_pedido = e.pedido_id AND p.empresa_id = e.empresa_id
            JOIN petalops.cliente c ON c.cliente_id = p.cliente_id AND c.empresa_id = p.empresa_id
            JOIN petalops.produccion pr ON pr.id_produccion = e.produccionid AND pr.empresa_id = e.empresa_id
            LEFT JOIN petalops.barrio b
              ON (
                    e.barrioid IS NOT NULL
                AND b.empresa_id = e.empresa_id
                AND b.id_barrio = e.barrioid
              )
              OR (
                    e.barrioid IS NULL
                AND b.empresa_id = e.empresa_id
                AND lower(b.nombre_barrio) = lower(e.barrionombre)
                AND (b.sucursal_id IS NULL OR b.sucursal_id = COALESCE(e.sucursalid, p.sucursal_id))
              )
            LEFT JOIN petalops.zona z ON z.id_zona = b.zona_id
            WHERE e.empresa_id = :empresa_id
              AND e.domiciliarioid IS NULL
              AND e.estadoentregaid = :estado_pendiente_id
              AND pr.estado_produccion_id = :estado_para_entrega
              {_pedido_producciones_para_entrega_sql("p")}
              AND COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega)
                  BETWEEN :fecha_desde AND :fecha_hasta
              AND lower(replace(replace(COALESCE(e.tipoentrega, ''), '-', '_'), ' ', '_'))
                  NOT IN :store_pickup_values
              AND lower(replace(replace(COALESCE(e.direccion, ''), '-', '_'), ' ', '_'))
                  NOT IN :store_pickup_values
              AND (:sucursal_id IS NULL OR COALESCE(e.sucursalid, p.sucursal_id) = :sucursal_id)
        ),
        productos AS (
            SELECT
                b.pedido_id,
                string_agg(
                    (
                        CASE
                            WHEN COALESCE(pd.cantidad, 0) > 1
                                THEN (
                                    CASE
                                        WHEN pd.cantidad = trunc(pd.cantidad)
                                            THEN trunc(pd.cantidad)::text
                                        ELSE pd.cantidad::text
                                    END
                                ) || ' x '
                            ELSE ''
                        END
                    ) ||
                    (
                        CASE
                            WHEN COALESCE(
                                CASE WHEN :mostrar_codigo_catalogo THEN NULLIF(prod.codigo_catalogo, '') END,
                                NULLIF(prod.codigo_producto, '')
                            ) IS NOT NULL
                                THEN COALESCE(
                                    CASE WHEN :mostrar_codigo_catalogo THEN NULLIF(prod.codigo_catalogo, '') END,
                                    NULLIF(prod.codigo_producto, '')
                                ) || ' - '
                            ELSE ''
                        END
                    ) ||
                    COALESCE(NULLIF(prod.nombre_producto, ''), 'Producto'),
                    ', '
                    ORDER BY pd.id_pedido_detalle
                ) AS arreglo,
                (
                    array_agg(
                        ps.imagen_url
                        ORDER BY pd.id_pedido_detalle
                    )
                    FILTER (WHERE ps.imagen_url IS NOT NULL)
                )[1] AS image_url
            FROM base b
            JOIN petalops.pedido_detalle pd
              ON (pd.pedido_id = b.pedido_id OR pd.id_pedido_detalle = b.pedido_detalle_id)
             AND pd.empresa_id = :empresa_id
            LEFT JOIN petalops.producto prod ON prod.id_producto = pd.producto_id AND prod.empresa_id = pd.empresa_id
            LEFT JOIN petalops.producto_sucursal ps
              ON ps.producto_id = prod.id_producto
             AND ps.sucursal_id = b.sucursal_id
             AND EXISTS (SELECT 1 FROM petalops.sucursal s WHERE s.id_sucursal = ps.sucursal_id AND s.empresa_id = pd.empresa_id)
            GROUP BY b.pedido_id
        )
        SELECT
            b.*,
            productos.arreglo,
            productos.image_url
        FROM base b
        LEFT JOIN productos ON productos.pedido_id = b.pedido_id
        ORDER BY b.fecha_programada ASC, b.id_entrega ASC
        OFFSET :offset_rows
        LIMIT :limit_rows
        """
    ).bindparams(bindparam("store_pickup_values", expanding=True))

    rows = db.execute(
        query,
        {
            "empresa_id": int(empresa_id),
            "mostrar_codigo_catalogo": mostrar_codigo_catalogo,
            "sucursal_id": int(sucursal_id) if sucursal_id is not None else None,
            "estado_pendiente_id": int(estado_pendiente_id),
            "estado_para_entrega": int(estado_para_entrega),
            "fecha_desde": fecha_desde,
            "fecha_hasta": fecha_hasta,
            "store_pickup_values": tuple(sorted(domicilio_service.STORE_PICKUP_TIPO_ENTREGA_VALUES)),
            "offset_rows": int((page - 1) * page_size),
            "limit_rows": int(page_size),
        },
    ).mappings().all()

    items: list[PedidoDisponibleItem] = []
    for row in rows:
        arreglo = _clean_product_summary(row.get("arreglo"))
        productos = [arreglo] if arreglo else []
        codigo_pedido = str(row.get("codigo_pedido") or "").strip() or None
        numero_pedido = codigo_pedido or str(row.get("numero_pedido") or row.get("pedido_id"))
        barrio_id = row.get("id_barrio") or row.get("barrioid")
        nombre_barrio = str(row.get("nombre_barrio") or row.get("barrionombre") or "").strip() or None
        zona_id = row.get("zona_id")
        nombre_zona = str(row.get("nombre_zona") or "").strip() or None

        items.append(
            PedidoDisponibleItem(
                id=int(row["pedido_id"]),
                idEntrega=int(row["id_entrega"]),
                pedidoID=int(row["pedido_id"]),
                produccionID=(int(row["produccionid"]) if row.get("produccionid") is not None else None),
                numeroPedido=numero_pedido,
                codigoPedido=codigo_pedido,
                arreglo=arreglo,
                nombreArreglo=arreglo,
                producto=arreglo,
                productos=productos,
                imageUrl=(str(row.get("image_url")) if row.get("image_url") else None),
                imagenUrl=(str(row.get("image_url")) if row.get("image_url") else None),
                imagenProductoUrl=(str(row.get("image_url")) if row.get("image_url") else None),
                cliente=str(row.get("cliente") or "Cliente"),
                destinatario=str(row.get("destinatario") or "") or None,
                telefonoDestino=str(row.get("telefonodestino") or "") or None,
                telefonoDestinatario=str(row.get("telefonodestino") or "") or None,
                celularDestinatario=str(row.get("telefonodestino") or "") or None,
                direccion=str(row.get("direccion") or "") or None,
                mensaje=str(row.get("mensaje") or "") or None,
                observacion=str(row.get("observacion") or "") or None,
                horaEntrega=str(row.get("rangohora") or "") or None,
                fechaEntregaProgramada=row.get("fecha_programada"),
                barrioId=(int(barrio_id) if barrio_id is not None else None),
                nombreBarrio=nombre_barrio,
                barrio=nombre_barrio,
                zonaId=(int(zona_id) if zona_id is not None else None),
                nombreZona=nombre_zona,
                zona=nombre_zona,
                estado="SIN_ASIGNAR",
                estadoProduccion=_estado_produccion_delivery(),
                estado_produccion=_estado_produccion_delivery(),
                prioridad=(str(row.get("prioridad") or "") or None),
                latitudDestino=(float(row["latituddestino"]) if row.get("latituddestino") is not None else None),
                longitudDestino=(float(row["longituddestino"]) if row.get("longituddestino") is not None else None),
            )
        )
    return items


def _domicilio_contadores(
    db: Session,
    empresa_id: int,
    sucursal_id: int | None,
    domiciliario_id: int,
    fecha_desde: datetime,
    fecha_hasta: datetime,
) -> DomicilioContadoresResponse:
    estado_para_entrega = produccion_service.estado_produccion_id(db, produccion_service.ESTADO_PARA_ENTREGA)
    latest_entrega_sq = _latest_entrega_id_subquery(db, empresa_id)
    entrega_actual = aliased(Entrega)
    base = (
        db.query(entrega_actual)
        .join(latest_entrega_sq, latest_entrega_sq.c.entrega_id == entrega_actual.idEntrega)
        .join(Pedido, and_(Pedido.idPedido == entrega_actual.pedidoID, Pedido.empresaID == entrega_actual.empresaID))
        .filter(
            entrega_actual.empresaID == int(empresa_id),
            Pedido.empresaID == int(empresa_id),
            _pedido_producciones_para_entrega_condition(Pedido, estado_para_entrega),
            func.coalesce(
                entrega_actual.reprogramadaPara,
                entrega_actual.fechaEntregaProgramada,
                entrega_actual.fechaEntrega,
            ).between(fecha_desde, fecha_hasta),
        )
    )
    if sucursal_id is not None:
        base = base.filter(func.coalesce(entrega_actual.sucursalID, Pedido.sucursalID) == int(sucursal_id))

    assigned_states = {
        "asignados": domicilio_service.resolve_estado_entrega_id(db, ESTADO_ASIGNADO),
        "en_camino": domicilio_service.resolve_estado_entrega_id(db, ESTADO_EN_RUTA),
        "entregados": domicilio_service.resolve_estado_entrega_id(db, ESTADO_ENTREGADO),
    }
    own_base = base.filter(entrega_actual.domiciliarioID == int(domiciliario_id))

    disponibles = _build_pedidos_sin_asignar_query(
        db=db,
        empresa_id=empresa_id,
        sucursal_id=sucursal_id,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
        include_location=False,
    ).order_by(None).count()

    return DomicilioContadoresResponse(
        asignados=int(own_base.filter(entrega_actual.estadoEntregaID == assigned_states["asignados"]).count()),
        enCamino=int(own_base.filter(entrega_actual.estadoEntregaID == assigned_states["en_camino"]).count()),
        entregados=int(own_base.filter(entrega_actual.estadoEntregaID == assigned_states["entregados"]).count()),
        disponibles=int(disponibles),
    )


def _metricas_base_params(
    empresa_id: int,
    sucursal_id: int | None,
    fecha_desde: date,
    fecha_hasta: date,
    domiciliario_id: int | None = None,
    estado_para_entrega: int = 4,
) -> dict:
    return {
        "empresa_id": int(empresa_id),
        "sucursal_id": (int(sucursal_id) if sucursal_id is not None else None),
        "fecha_desde": datetime.combine(fecha_desde, datetime.min.time()),
        "fecha_hasta": datetime.combine(fecha_hasta + timedelta(days=1), datetime.min.time()),
        "domiciliario_id": (int(domiciliario_id) if domiciliario_id is not None else None),
        "estado_para_entrega": int(estado_para_entrega),
    }


def _metricas_where_sql() -> str:
    return f"""
        e.empresa_id = :empresa_id
        AND (:sucursal_id IS NULL OR COALESCE(e.sucursalid, p.sucursal_id) = :sucursal_id)
        AND (:domiciliario_id IS NULL OR e.domiciliarioid = :domiciliario_id)
        AND upper(COALESCE(ep.nombre_estado, '')) <> 'CREADO'
        AND COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega, e.createdat) >= :fecha_desde
        AND COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega, e.createdat) < :fecha_hasta
        {_not_store_pickup_sql("e")}
        {_pedido_producciones_para_entrega_sql("p")}
    """


def _metricas_select_sql(group_expr: str, extra_select: str = "") -> str:
    return f"""
        SELECT
            {group_expr} AS grupo,
            {extra_select}
            COUNT(*)::int AS total,
            COUNT(*) FILTER (WHERE ee.codigo = 'pendiente')::int AS pendientes,
            COUNT(*) FILTER (WHERE ee.codigo = 'asignado')::int AS asignados,
            COUNT(*) FILTER (WHERE ee.codigo = 'en_ruta')::int AS en_ruta,
            COUNT(*) FILTER (WHERE ee.codigo = 'entregado')::int AS entregados,
            COUNT(*) FILTER (WHERE ee.codigo = 'no_entregado')::int AS no_entregados,
            COUNT(*) FILTER (WHERE ee.codigo = 'cancelado')::int AS cancelados,
            COUNT(*) FILTER (WHERE NULLIF(TRIM(COALESCE(e.motivonoentregado, '')), '') IS NOT NULL)::int AS novedades,
            ROUND(
                100.0 * COUNT(*) FILTER (WHERE ee.codigo = 'entregado') / NULLIF(COUNT(*), 0),
                2
            )::float AS tasa_entrega,
            ROUND(
                AVG(EXTRACT(EPOCH FROM (e.fechaentrega - e.fechaasignacion)) / 60.0)
                FILTER (WHERE ee.codigo = 'entregado' AND e.fechaentrega IS NOT NULL AND e.fechaasignacion IS NOT NULL),
                2
            )::float AS tiempo_promedio_entrega_min,
            ROUND(SUM(COALESCE(p.costo_domicilio, b.costo_domicilio, 0)), 2)::float AS costo_domicilio_total,
            ROUND(AVG(COALESCE(p.costo_domicilio, b.costo_domicilio, 0)), 2)::float AS costo_domicilio_promedio
        FROM petalops.entrega e
        JOIN petalops.pedido p
          ON p.id_pedido = e.pedido_id
         AND p.empresa_id = e.empresa_id
        LEFT JOIN petalops.estado_entrega ee
          ON ee.id_estado_entrega = e.estadoentregaid
        LEFT JOIN petalops.estado_pedido ep
          ON ep.id_estado_pedido = p.estado_pedido_id
        LEFT JOIN petalops.empleado emp
          ON emp.id_empleado = e.domiciliarioid
         AND emp.empresa_id = e.empresa_id
        LEFT JOIN petalops.barrio b
          ON b.id_barrio = e.barrioid
         AND b.empresa_id = e.empresa_id
        WHERE {_metricas_where_sql()}
        GROUP BY {group_expr}
    """


def _metricas_item(row, *, group_by: str) -> DomicilioMetricasItem:
    data = dict(row)
    grupo = str(data.get("grupo") or "Sin dato")
    if group_by == "domiciliario" and data.get("domiciliario"):
        grupo = str(data.get("domiciliario"))
    if group_by == "barrio" and data.get("barrio"):
        grupo = str(data.get("barrio"))
    if group_by == "zona" and data.get("zona"):
        grupo = str(data.get("zona"))
    return DomicilioMetricasItem(
        grupo=grupo,
        periodo=str(data.get("periodo")) if data.get("periodo") is not None else (grupo if group_by in {"anio", "mes", "dia"} else None),
        domiciliarioID=(int(data["domiciliario_id"]) if data.get("domiciliario_id") is not None else None),
        domiciliario=data.get("domiciliario"),
        domiciliarioImagenUrl=(str(data.get("domiciliario_imagen_url")) if data.get("domiciliario_imagen_url") else None),
        fotoUrl=(str(data.get("domiciliario_imagen_url")) if data.get("domiciliario_imagen_url") else None),
        imageUrl=(str(data.get("domiciliario_imagen_url")) if data.get("domiciliario_imagen_url") else None),
        estadoEntrega=data.get("estado_entrega"),
        estadoPedido=data.get("estado_pedido"),
        novedad=data.get("novedad"),
        barrioID=(int(data["barrio_id"]) if data.get("barrio_id") is not None else None),
        barrio=data.get("barrio"),
        zonaID=(int(data["zona_id"]) if data.get("zona_id") is not None else None),
        zona=data.get("zona"),
        total=int(data.get("total") or 0),
        pendientes=int(data.get("pendientes") or 0),
        asignados=int(data.get("asignados") or 0),
        enRuta=int(data.get("en_ruta") or 0),
        entregados=int(data.get("entregados") or 0),
        noEntregados=int(data.get("no_entregados") or 0),
        cancelados=int(data.get("cancelados") or 0),
        novedades=int(data.get("novedades") or 0),
        tasaEntrega=float(data.get("tasa_entrega") or 0),
        tiempoPromedioEntregaMin=(float(data["tiempo_promedio_entrega_min"]) if data.get("tiempo_promedio_entrega_min") is not None else None),
        costoDomicilioTotal=float(data.get("costo_domicilio_total") or 0),
        costoDomicilioPromedio=float(data.get("costo_domicilio_promedio") or 0),
    )


def _metricas_rows(
    db: Session,
    params: dict,
    group_by: str,
) -> list[DomicilioMetricasItem]:
    group_specs = {
        "anio": (
            "to_char(date_trunc('year', COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega, e.createdat)), 'YYYY')",
            "to_char(date_trunc('year', COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega, e.createdat)), 'YYYY') AS periodo, ",
            "grupo ASC",
        ),
        "mes": (
            "to_char(date_trunc('month', COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega, e.createdat)), 'YYYY-MM')",
            "to_char(date_trunc('month', COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega, e.createdat)), 'YYYY-MM') AS periodo, ",
            "grupo ASC",
        ),
        "dia": (
            "to_char(date_trunc('day', COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega, e.createdat)), 'YYYY-MM-DD')",
            "to_char(date_trunc('day', COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega, e.createdat)), 'YYYY-MM-DD') AS periodo, ",
            "grupo ASC",
        ),
        "domiciliario": (
            "COALESCE(e.domiciliarioid::text, 'sin_domiciliario')",
            "MIN(e.domiciliarioid) AS domiciliario_id, COALESCE(MAX(emp.nombre_empleado), 'Sin domiciliario') AS domiciliario, MAX(emp.foto_url) AS domiciliario_imagen_url, ",
            "total DESC, grupo ASC",
        ),
        "estadoEntrega": (
            "COALESCE(ee.nombre, ee.codigo, 'Sin estado')",
            "COALESCE(ee.nombre, ee.codigo, 'Sin estado') AS estado_entrega, ",
            "total DESC, grupo ASC",
        ),
        "estadoPedido": (
            "COALESCE(ep.nombre_estado, 'Sin estado')",
            "COALESCE(ep.nombre_estado, 'Sin estado') AS estado_pedido, ",
            "total DESC, grupo ASC",
        ),
        "novedad": (
            "COALESCE(NULLIF(TRIM(e.motivonoentregado), ''), 'Sin novedad')",
            "COALESCE(NULLIF(TRIM(e.motivonoentregado), ''), 'Sin novedad') AS novedad, ",
            "total DESC, grupo ASC",
        ),
        "barrio": (
            "COALESCE(e.barrioid::text, LOWER(COALESCE(e.barrionombre, b.nombre_barrio, 'sin_barrio')))",
            "MIN(e.barrioid) AS barrio_id, COALESCE(MAX(e.barrionombre), MAX(b.nombre_barrio), 'Sin barrio') AS barrio, ",
            "total DESC, grupo ASC",
        ),
        "zona": (
            "COALESCE(b.zona_id::text, 'sin_zona')",
            "MIN(b.zona_id) AS zona_id, CASE WHEN MIN(b.zona_id) IS NULL THEN 'Sin zona' ELSE CONCAT('Zona ', MIN(b.zona_id)) END AS zona, ",
            "total DESC, grupo ASC",
        ),
    }
    group_expr, extra_select, order_by = group_specs[group_by]
    rows = db.execute(
        text(f"{_metricas_select_sql(group_expr, extra_select)} ORDER BY {order_by}"),
        params,
    ).mappings().all()
    return [_metricas_item(row, group_by=group_by) for row in rows]


def _metricas_resumen(db: Session, params: dict) -> DomicilioMetricasResumen:
    row = db.execute(
        text(
            f"""
            SELECT *
            FROM (
                {_metricas_select_sql("1", "")}
            ) s
            """
        ),
        params,
    ).mappings().first()
    item = _metricas_item(row or {}, group_by="total")
    return DomicilioMetricasResumen(
        total=item.total,
        pendientes=item.pendientes,
        asignados=item.asignados,
        enRuta=item.enRuta,
        entregados=item.entregados,
        noEntregados=item.noEntregados,
        cancelados=item.cancelados,
        novedades=item.novedades,
        tasaEntrega=item.tasaEntrega,
        tiempoPromedioEntregaMin=item.tiempoPromedioEntregaMin,
        costoDomicilioTotal=item.costoDomicilioTotal,
        costoDomicilioPromedio=item.costoDomicilioPromedio,
    )


def _metricas_novedades_detalle(db: Session, params: dict) -> list[DomicilioMetricasNovedadDetalle]:
    rows = db.execute(
        text(
            f"""
            SELECT
                e.id_entrega,
                e.pedido_id,
                p.numero_pedido,
                p.codigo_pedido,
                c.nombre_completo AS cliente,
                e.destinatario,
                e.telefonodestino,
                e.direccion,
                e.barrioid AS barrio_id,
                COALESCE(e.barrionombre, b.nombre_barrio) AS barrio,
                b.zona_id,
                CASE WHEN b.zona_id IS NULL THEN NULL ELSE CONCAT('Zona ', b.zona_id) END AS zona,
                e.domiciliarioid AS domiciliario_id,
                emp.nombre_empleado AS domiciliario,
                COALESCE(ee.nombre, ee.codigo) AS estado_entrega,
                ep.nombre_estado AS estado_pedido,
                TRIM(e.motivonoentregado) AS novedad,
                e.intentonumero,
                e.fechaentregaprogramada,
                e.fechaentrega,
                e.reprogramadapara
            FROM petalops.entrega e
            JOIN petalops.pedido p
              ON p.id_pedido = e.pedido_id
             AND p.empresa_id = e.empresa_id
            LEFT JOIN petalops.cliente c
              ON c.cliente_id = p.cliente_id
             AND c.empresa_id = p.empresa_id
            LEFT JOIN petalops.estado_entrega ee
              ON ee.id_estado_entrega = e.estadoentregaid
            LEFT JOIN petalops.estado_pedido ep
              ON ep.id_estado_pedido = p.estado_pedido_id
            LEFT JOIN petalops.empleado emp
              ON emp.id_empleado = e.domiciliarioid
             AND emp.empresa_id = e.empresa_id
            LEFT JOIN petalops.barrio b
              ON b.id_barrio = e.barrioid
             AND b.empresa_id = e.empresa_id
            WHERE {_metricas_where_sql()}
              AND NULLIF(TRIM(COALESCE(e.motivonoentregado, '')), '') IS NOT NULL
            ORDER BY
                COALESCE(e.reprogramadapara, e.fechaentregaprogramada, e.fechaentrega, e.createdat) DESC,
                e.id_entrega DESC
            """
        ),
        params,
    ).mappings().all()

    detalles: list[DomicilioMetricasNovedadDetalle] = []
    for row in rows:
        data = dict(row)
        codigo_pedido = str(data["codigo_pedido"]).strip() if data.get("codigo_pedido") else None
        numero_pedido_base = str(data.get("numero_pedido") or data.get("pedido_id"))
        numero_pedido = numero_pedido_base if int(params.get("empresa_id") or 0) == 3 else (codigo_pedido or numero_pedido_base)
        detalles.append(
            DomicilioMetricasNovedadDetalle(
                idEntrega=int(data["id_entrega"]),
                pedidoID=int(data["pedido_id"]),
                numeroPedido=numero_pedido,
                codigoPedido=codigo_pedido,
                cliente=(str(data.get("cliente")).strip() if data.get("cliente") else None),
                destinatario=(str(data.get("destinatario")).strip() if data.get("destinatario") else None),
                telefonoDestino=(str(data.get("telefonodestino")).strip() if data.get("telefonodestino") else None),
                direccion=(str(data.get("direccion")).strip() if data.get("direccion") else None),
                barrioID=(int(data["barrio_id"]) if data.get("barrio_id") is not None else None),
                barrio=(str(data.get("barrio")).strip() if data.get("barrio") else None),
                zonaID=(int(data["zona_id"]) if data.get("zona_id") is not None else None),
                zona=(str(data.get("zona")).strip() if data.get("zona") else None),
                domiciliarioID=(int(data["domiciliario_id"]) if data.get("domiciliario_id") is not None else None),
                domiciliario=(str(data.get("domiciliario")).strip() if data.get("domiciliario") else None),
                estadoEntrega=(str(data.get("estado_entrega")).strip() if data.get("estado_entrega") else None),
                estadoPedido=(str(data.get("estado_pedido")).strip() if data.get("estado_pedido") else None),
                novedad=str(data.get("novedad") or "").strip(),
                intentoNumero=int(data.get("intentonumero") or 1),
                fechaEntregaProgramada=data.get("fechaentregaprogramada"),
                fechaEntrega=data.get("fechaentrega"),
                reprogramadaPara=data.get("reprogramadapara"),
            )
        )
    return detalles


def _domiciliario_estado(row: Domiciliario) -> str:
    estado = str(getattr(row, "estado", "") or "").strip()
    if estado:
        return estado
    return "Activo" if bool(row.activo) else "Inactivo"


def _domiciliario_item(row: Domiciliario, pedidos_activos: int = 0) -> DomiciliarioItem:
    return DomiciliarioItem(
        idDomiciliario=int(row.idDomiciliario),
        usuarioID=(int(row.usuarioID) if getattr(row, "usuarioID", None) is not None else None),
        login=(str(row.usuario).strip() if getattr(row, "usuario", None) else None),
        nombre=str(row.nombre or ""),
        telefono=(str(row.telefono).strip() if getattr(row, "telefono", None) else None),
        tipo=(str(row.tipo).strip() if getattr(row, "tipo", None) else "Interno"),
        estado=_domiciliario_estado(row),
        vehiculo=(str(row.vehiculo).strip() if getattr(row, "vehiculo", None) else None),
        placa=(str(row.placa).strip() if getattr(row, "placa", None) else None),
        detalleVehiculo=(str(row.detalleVehiculo).strip() if getattr(row, "detalleVehiculo", None) else None),
        pedidosActivos=int(pedidos_activos),
        activo=bool(row.activo),
    )


def _assert_admin_can_manage_domiciliarios(auth):
    if not _actor_can_override_delivery(auth):
        raise _err(
            "DOMICILIARIO_ADMIN_REQUIRED",
            "Se requiere acceso al modulo Domicilios para editar domiciliarios",
            status_code=403,
        )


def _assert_admin_can_correct_trazabilidad(auth):
    if not _actor_can_override_delivery(auth):
        raise _err(
            "DOMICILIO_TRAZABILIDAD_ADMIN_REQUIRED",
            "Se requiere acceso al modulo Domicilios para corregir la trazabilidad",
            status_code=403,
        )


def _estado_trazabilidad_norm(value: str | int | None) -> str:
    raw = str(value or "").strip()
    compact = (
        unicodedata.normalize("NFKD", raw)
        .encode("ascii", "ignore")
        .decode("ascii")
        .lower()
        .replace("_", "")
        .replace("-", "")
        .replace(" ", "")
    )
    if compact in {"paraentrega", "paraentregar", "listo", "terminado"}:
        return produccion_service.ESTADO_PARA_ENTREGA
    return domicilio_service.estado_norm(value)


_TRAZABILIDAD_ENTREGA_FIELDS = {
    ESTADO_ASIGNADO: "fechaAsignacion",
    ESTADO_EN_RUTA: "fechaSalida",
    ESTADO_ENTREGADO: "fechaEntrega",
    ESTADO_NO_ENTREGADO: "fechaEntrega",
}

_TRAZABILIDAD_ORDER = {
    produccion_service.ESTADO_PARA_ENTREGA: 0,
    ESTADO_ASIGNADO: 1,
    ESTADO_EN_RUTA: 2,
    ESTADO_ENTREGADO: 3,
    ESTADO_NO_ENTREGADO: 3,
}


def _datetime_naive_colombia(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(COLOMBIA_TZ).replace(tzinfo=None)
    return value


def _estado_entrega_reached(actual: str, target: str) -> bool:
    if actual == target:
        return True
    actual_order = _TRAZABILIDAD_ORDER.get(actual)
    target_order = _TRAZABILIDAD_ORDER.get(target)
    if actual_order is None or target_order is None:
        return False
    return actual_order >= target_order


def _latest_para_entrega_timestamp(producciones: list[Produccion]) -> datetime | None:
    values = [
        _datetime_naive_colombia(getattr(produccion, "fechaFinalizacion", None))
        for produccion in producciones
        if getattr(produccion, "fechaFinalizacion", None) is not None
    ]
    return max(values) if values else None


def _validate_fecha_coherente_con_entrega(entrega: Entrega, pedido: Pedido, fecha_efectiva: datetime):
    referencia = _fecha_entrega_programada(entrega) or getattr(pedido, "fechaPedido", None)
    referencia = _datetime_naive_colombia(referencia)
    if referencia is None:
        return
    if fecha_efectiva.date() != referencia.date():
        raise _err(
            "DOMICILIO_TRAZABILIDAD_FECHA_ENTREGA_INVALIDA",
            "La fecha efectiva debe coincidir con la fecha de entrega programada del pedido",
            status_code=400,
        )


def _build_trazabilidad_timeline(
    entrega: Entrega,
    producciones: list[Produccion],
    *,
    estado_target: str,
    fecha_target: datetime,
) -> list[tuple[str, datetime]]:
    para_entrega_at = _latest_para_entrega_timestamp(producciones)
    if estado_target == produccion_service.ESTADO_PARA_ENTREGA:
        para_entrega_at = fecha_target

    fecha_asignacion = _datetime_naive_colombia(getattr(entrega, "fechaAsignacion", None))
    fecha_salida = _datetime_naive_colombia(getattr(entrega, "fechaSalida", None))
    fecha_entrega = _datetime_naive_colombia(getattr(entrega, "fechaEntrega", None))
    if estado_target == ESTADO_ASIGNADO:
        fecha_asignacion = fecha_target
    elif estado_target == ESTADO_EN_RUTA:
        fecha_salida = fecha_target
    elif estado_target in {ESTADO_ENTREGADO, ESTADO_NO_ENTREGADO}:
        fecha_entrega = fecha_target

    terminal_estado = domicilio_service.estado_norm(entrega.estadoEntregaID)
    if terminal_estado not in {ESTADO_ENTREGADO, ESTADO_NO_ENTREGADO}:
        terminal_estado = estado_target if estado_target in {ESTADO_ENTREGADO, ESTADO_NO_ENTREGADO} else ESTADO_ENTREGADO

    timestamps = [
        (produccion_service.ESTADO_PARA_ENTREGA, para_entrega_at),
        (ESTADO_ASIGNADO, fecha_asignacion),
        (ESTADO_EN_RUTA, fecha_salida),
        (terminal_estado, fecha_entrega),
    ]

    return [(estado, value) for estado, value in timestamps if value is not None]


def _validate_trazabilidad_cronologica(timeline: list[tuple[str, datetime]]):
    ordered = sorted(timeline, key=lambda item: _TRAZABILIDAD_ORDER.get(item[0], 99))
    previous_estado = None
    previous_fecha = None
    for estado, fecha in ordered:
        if previous_fecha is not None and fecha < previous_fecha:
            raise _err(
                "DOMICILIO_TRAZABILIDAD_SECUENCIA_INVALIDA",
                f"La fecha de {estado} no puede ser anterior a {previous_estado}",
                status_code=400,
            )
        previous_estado = estado
        previous_fecha = fecha


def _normalize_login_part(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", ascii_value.lower())


def _base_login_from_name(nombre: str) -> str:
    parts = [_normalize_login_part(part) for part in str(nombre or "").strip().split()]
    parts = [part for part in parts if part]
    if len(parts) >= 2:
        return f"{parts[0][0]}{parts[1]}"[:70]
    if parts:
        return parts[0][:70]
    return "domiciliario"


def _default_domiciliario_password(nombre: str) -> str:
    first_name = str(nombre or "").strip().split()[0]
    normalized = unicodedata.normalize("NFKD", first_name)
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii")
    clean = re.sub(r"[^A-Za-z0-9]+", "", ascii_value)
    if not clean:
        clean = "Domiciliario"
    return f"{clean[:1].upper()}{clean[1:].lower()}123"


def _next_unique_domiciliario_login(db: Session, empresa_id: int, nombre: str) -> str:
    base = _base_login_from_name(nombre)
    login = base
    suffix = 1
    while True:
        existing_user = (
            db.query(Usuario.idusuario)
            .filter(func.lower(Usuario.login) == login.lower())
            .first()
        )
        existing_employee = (
            db.query(Domiciliario.idDomiciliario)
            .filter(
                Domiciliario.empresaID == int(empresa_id),
                func.lower(func.coalesce(Domiciliario.usuario, "")) == login.lower(),
            )
            .first()
        )
        if not existing_user and not existing_employee:
            return login
        suffix += 1
        login = f"{base}{suffix}"


def _validate_domiciliario_estado(raw_estado: str | None, activo: bool | None = None) -> tuple[str, int]:
    estado = str(raw_estado or "").strip().title()
    if not estado:
        estado = "Activo" if activo is not False else "Inactivo"
    if estado not in {"Activo", "Inactivo", "Eliminado"}:
        raise _err("DOMICILIARIO_ESTADO_INVALID", "Estado debe ser Activo, Inactivo o Eliminado", status_code=400)
    if activo is not None:
        return ("Activo" if activo else "Inactivo") if raw_estado is None else estado, (1 if activo else 0)
    return estado, (1 if estado == "Activo" else 0)


def _resolve_domiciliario_role(db: Session, empresa_id: int) -> Rol:
    rol = (
        db.query(Rol)
        .filter(Rol.empresaID == int(empresa_id), func.lower(Rol.nombreRol) == "domiciliario")
        .first()
    )
    if rol:
        return rol

    rol = Rol(empresaID=int(empresa_id), nombreRol="Domiciliario")
    db.add(rol)
    db.flush()
    return rol


@router.get("/pedidos/{numero_pedido}/evidencias", response_model=DomicilioEvidenciasResponse)
def obtener_evidencias_pedido(
    numero_pedido: int,
    empresa_id: int = Query(..., alias="empresaID", gt=0),
    sucursal_id: int = Query(..., alias="sucursalID", gt=0),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    if (
        not is_empresa_admin_context(auth)
        and auth.sucursalID is not None
        and int(auth.sucursalID) != sucursal_id
    ):
        raise _err("DOMICILIO_SCOPE_INVALID", "Sin acceso a la sucursal indicada", status_code=403)
    try:
        _assert_sucursal_empresa(db, empresa_id, sucursal_id)
        pedido = db.query(Pedido).filter(
            Pedido.numeroPedido == numero_pedido,
            Pedido.empresaID == empresa_id,
            Pedido.sucursalID == sucursal_id,
        ).first()
        if pedido is None:
            raise _err("PEDIDO_NOT_FOUND", "Pedido no encontrado", status_code=404)
        entrega = db.query(Entrega).filter(
            Entrega.pedidoID == pedido.idPedido,
            Entrega.empresaID == pedido.empresaID,
        ).order_by(
            Entrega.intentoNumero.desc().nullslast(), Entrega.idEntrega.desc(),
        ).first()
        if entrega is not None and entrega.sucursalID not in (None, sucursal_id):
            raise _err("DOMICILIO_SCOPE_INVALID", "Entrega fuera de la sucursal indicada", status_code=403)

        def optional_text(value):
            return str(value).strip() or None if value is not None else None

        return DomicilioEvidenciasResponse(
            numero_pedido=pedido.numeroPedido,
            id_pedido=pedido.idPedido,
            id_entrega=entrega.idEntrega if entrega else None,
            estado=_estado_api(entrega).lower() if entrega else None,
            firma_nombre=optional_text(entrega.firmaNombre) if entrega else None,
            firma_documento=optional_text(entrega.firmaDocumento) if entrega else None,
            observaciones=optional_text(entrega.observaciones) if entrega else None,
            evidencia_entrega_url=optional_text(entrega.evidenciaFotoUrl) if entrega else None,
            evidencia_firma_url=optional_text(entrega.firmaImagenUrl) if entrega else None,
        )
    except SQLAlchemyError as exc:
        domicilios_logger.exception("Error consultando evidencias del pedido %s", numero_pedido)
        raise _err("DOMICILIO_EVIDENCIAS_ERROR", "No fue posible consultar las evidencias", status_code=500) from exc


@router.get("/domiciliarios", response_model=DomiciliarioListResponse)
def listar_domiciliarios(
    empresa_id: int = Query(..., alias="empresaID"),
    sucursal_id: int | None = Query(None, alias="sucursalID"),
    solo_activos: bool = Query(True, alias="soloActivos"),
    estado: str | None = Query(None),
    search_term: str | None = Query(None, alias="q"),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_sucursal_empresa(db, empresa_id, sucursal_id)
    q = db.query(Domiciliario).filter(Domiciliario.empresaID == int(empresa_id))
    q = q.filter(func.upper(Domiciliario.cargo) == "DOMICILIARIO")
    if sucursal_id is not None:
        q = q.filter(Domiciliario.sucursalID == int(sucursal_id))

    estado_filter = str(estado or "").strip().lower()
    if solo_activos and not estado_filter:
        q = q.filter(_activo_truthy(Domiciliario.activo))
        q = q.filter(func.lower(func.coalesce(Domiciliario.estado, "Activo")) != "eliminado")

    if estado_filter and estado_filter not in {"todos", "todos los estados"}:
        if estado_filter == "activo":
            q = q.filter(_activo_truthy(Domiciliario.activo))
            q = q.filter(func.lower(func.coalesce(Domiciliario.estado, "Activo")) != "eliminado")
        elif estado_filter == "inactivo":
            q = q.filter(or_(Domiciliario.activo == 0, func.lower(Domiciliario.estado) == "inactivo"))
        elif estado_filter == "eliminado":
            q = q.filter(func.lower(Domiciliario.estado) == "eliminado")
        else:
            raise _err("DOMICILIARIO_ESTADO_FILTER_INVALID", "Filtro de estado invalido", status_code=400)

    search = str(search_term or "").strip()
    if search:
        pattern = f"%{search}%"
        q = q.filter(
            or_(
                cast(Domiciliario.idDomiciliario, String).ilike(pattern),
                Domiciliario.nombre.ilike(pattern),
                Domiciliario.telefono.ilike(pattern),
                Domiciliario.tipo.ilike(pattern),
                Domiciliario.vehiculo.ilike(pattern),
            )
        )

    rows = q.order_by(Domiciliario.nombre.asc()).all()
    return DomiciliarioListResponse(
        items=[
            _domiciliario_item(
                row,
                domicilio_service.count_entregas_activas(
                    db=db,
                    empresa_id=int(empresa_id),
                    sucursal_id=(int(row.sucursalID) if row.sucursalID is not None else None),
                    domiciliario_id=int(row.idDomiciliario),
                ),
            )
            for row in rows
        ]
    )


@router.post(
    "/domiciliarios",
    response_model=DomiciliarioCreateResponse,
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
def crear_domiciliario(
    payload: DomiciliarioCreateRequest,
    empresa_id: int = Query(..., alias="empresaID"),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_admin_can_manage_domiciliarios(auth)

    nombre = payload.nombre.strip()
    if not nombre:
        raise _err("DOMICILIARIO_NOMBRE_INVALID", "Nombre de domiciliario invalido", status_code=400)

    sucursal_id = int(payload.sucursalID if payload.sucursalID is not None else (auth.sucursalID or 0))
    if not sucursal_id:
        raise _err("DOMICILIARIO_SUCURSAL_REQUIRED", "Sucursal requerida para crear domiciliario", status_code=400)

    sucursal = (
        db.query(Sucursal)
        .filter(Sucursal.idSucursal == int(sucursal_id), Sucursal.empresaID == int(empresa_id))
        .first()
    )
    if not sucursal:
        raise _err("DOMICILIARIO_SUCURSAL_INVALID", "Sucursal invalida para la empresa", status_code=400)

    estado, activo_flag = _validate_domiciliario_estado(payload.estado, payload.activo)
    login = _next_unique_domiciliario_login(db, int(empresa_id), nombre)
    email = f"{login}@petalops.local"
    password_temporal = _default_domiciliario_password(nombre)
    password_hash = pwd_context.hash(password_temporal)
    rol = _resolve_domiciliario_role(db, int(empresa_id))

    usuario = Usuario(
        empresaID=int(empresa_id),
        sucursalID=int(sucursal_id),
        nombre=nombre,
        login=login,
        email=email,
        passwordHash=password_hash,
        rolID=int(rol.idRol),
        estado=estado,
        esSuperadmin=False,
        createdAt=colombia_now_naive(),
        updatedAt=colombia_now_naive(),
    )
    db.add(usuario)
    db.flush()

    domiciliario = Domiciliario(
        empresaID=int(empresa_id),
        sucursalID=int(sucursal_id),
        usuarioID=int(usuario.idusuario),
        nombre=nombre,
        cargo="Domiciliario",
        usuario=login,
        email=email,
        telefono=(payload.telefono.strip() if payload.telefono else None),
        tipo=(payload.tipo.strip() if payload.tipo else "Interno"),
        estado=estado,
        vehiculo=(payload.vehiculo.strip() if payload.vehiculo else None),
        placa=(payload.placa.strip() if payload.placa else None),
        detalleVehiculo=(payload.detalleVehiculo.strip() if payload.detalleVehiculo else None),
        activo=activo_flag,
        createdAt=colombia_now_naive(),
        updatedAt=colombia_now_naive(),
    )
    db.add(domiciliario)
    db.commit()
    db.refresh(domiciliario)

    item = _domiciliario_item(domiciliario, pedidos_activos=0)
    return DomiciliarioCreateResponse(**item.model_dump(), passwordTemporal=password_temporal)


@router.put(
    "/domiciliarios/{domiciliario_id}",
    response_model=DomiciliarioItem,
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
def actualizar_domiciliario(
    domiciliario_id: int,
    payload: DomiciliarioUpdateRequest,
    empresa_id: int = Query(..., alias="empresaID"),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_admin_can_manage_domiciliarios(auth)

    domiciliario = (
        db.query(Domiciliario)
        .filter(
            Domiciliario.idDomiciliario == int(domiciliario_id),
            Domiciliario.empresaID == int(empresa_id),
            func.upper(Domiciliario.cargo) == "DOMICILIARIO",
        )
        .first()
    )
    if not domiciliario:
        raise _err("DOMICILIARIO_NOT_FOUND", "Domiciliario no encontrado", status_code=404)

    has_changes = False

    if payload.nombre is not None:
        nombre = payload.nombre.strip()
        if not nombre:
            raise _err("DOMICILIARIO_NOMBRE_INVALID", "Nombre de domiciliario invalido", status_code=400)
        domiciliario.nombre = nombre
        has_changes = True

    if payload.sucursalID is not None:
        sucursal = (
            db.query(Sucursal)
            .filter(
                Sucursal.idSucursal == int(payload.sucursalID),
                Sucursal.empresaID == int(empresa_id),
            )
            .first()
        )
        if not sucursal:
            raise _err("DOMICILIARIO_SUCURSAL_INVALID", "Sucursal invalida para la empresa", status_code=400)
        domiciliario.sucursalID = int(payload.sucursalID)
        has_changes = True

    if payload.telefono is not None:
        telefono = payload.telefono.strip()
        domiciliario.telefono = telefono or None
        has_changes = True

    if payload.tipo is not None:
        tipo = payload.tipo.strip()
        domiciliario.tipo = tipo or None
        has_changes = True

    if payload.estado is not None:
        estado, activo_flag = _validate_domiciliario_estado(payload.estado)
        domiciliario.estado = estado
        domiciliario.activo = activo_flag
        has_changes = True

    if payload.vehiculo is not None:
        vehiculo = payload.vehiculo.strip()
        domiciliario.vehiculo = vehiculo or None
        has_changes = True

    if payload.placa is not None:
        placa = payload.placa.strip()
        domiciliario.placa = placa or None
        has_changes = True

    if payload.detalleVehiculo is not None:
        detalle_vehiculo = payload.detalleVehiculo.strip()
        domiciliario.detalleVehiculo = detalle_vehiculo or None
        has_changes = True

    if payload.activo is not None:
        domiciliario.activo = 1 if payload.activo else 0
        if payload.estado is None:
            domiciliario.estado = "Activo" if payload.activo else "Inactivo"
        has_changes = True

    if not has_changes:
        raise _err("DOMICILIARIO_UPDATE_EMPTY", "No hay campos para actualizar", status_code=400)

    domiciliario.updatedAt = colombia_now_naive()
    db.commit()
    db.refresh(domiciliario)

    pedidos_activos = domicilio_service.count_entregas_activas(
        db=db,
        empresa_id=int(empresa_id),
        sucursal_id=(int(domiciliario.sucursalID) if domiciliario.sucursalID is not None else None),
        domiciliario_id=int(domiciliario.idDomiciliario),
    )
    return _domiciliario_item(domiciliario, pedidos_activos=pedidos_activos)


@router.delete(
    "/domiciliarios/{domiciliario_id}",
    response_model=DomiciliarioDeleteResponse,
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
def eliminar_domiciliario(
    domiciliario_id: int,
    empresa_id: int = Query(..., alias="empresaID"),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_admin_can_manage_domiciliarios(auth)

    domiciliario = (
        db.query(Domiciliario)
        .filter(
            Domiciliario.idDomiciliario == int(domiciliario_id),
            Domiciliario.empresaID == int(empresa_id),
            func.upper(Domiciliario.cargo) == "DOMICILIARIO",
        )
        .first()
    )
    if not domiciliario:
        raise _err("DOMICILIARIO_NOT_FOUND", "Domiciliario no encontrado", status_code=404)

    pedidos_activos = domicilio_service.count_entregas_activas(
        db=db,
        empresa_id=int(empresa_id),
        sucursal_id=(int(domiciliario.sucursalID) if domiciliario.sucursalID is not None else None),
        domiciliario_id=int(domiciliario.idDomiciliario),
    )
    if pedidos_activos > 0:
        raise _err(
            "DOMICILIARIO_DELETE_HAS_ACTIVE_ORDERS",
            "No se puede eliminar un domiciliario con pedidos activos",
            status_code=409,
        )

    domiciliario.activo = 0
    domiciliario.estado = "Eliminado"
    domiciliario.updatedAt = colombia_now_naive()
    db.commit()

    return DomiciliarioDeleteResponse(
        status="ok",
        idDomiciliario=int(domiciliario.idDomiciliario),
        estado="Eliminado",
    )


# Keep these immutable expressions identical to the Domicilios trigram indexes.
_SEARCH_ACCENTS = "áàäâãåéèëêíìïîóòöôõúùüûñç\u0300\u0301\u0302\u0303\u0308"
_SEARCH_ASCII = "aaaaaaeeeeiiiiooooouuuunc"
_SEARCH_FIELDS = {
    Entrega: ("destinatario", "telefonoDestino", "direccion", "barrioNombre",
              "mensaje", "observacionGeneral", "observaciones", "motivoNoEntregado"),
    Cliente: ("nombreCompleto", "telefono", "telefonoCompleto", "email"),
    Pedido: ("codigoPedido",),
    Producto: ("nombreProducto", "codigoProducto", "codigoCatalogo", "descripcion"),
    PedidoDetalle: ("observacionesPersonalizados",),
    Barrio: ("nombreBarrio",),
    Zona: ("nombreZona",),
    Domiciliario: ("nombre", "telefono", "email", "usuario"),
    EstadoEntrega: ("codigo", "nombre"),
}


def _delivery_search_document(model):
    # SQL literals are fixed constants, never user input. This also allows
    # PostgreSQL generic prepared plans to match the expression indexes.
    empty, space = literal_column("''"), literal_column("' '")
    fields = [func.coalesce(getattr(model, name), empty) for name in _SEARCH_FIELDS[model]]
    document = fields[0]
    for field in fields[1:]:
        document = document + space + field
    return func.translate(func.lower(document), literal_column(f"'{_SEARCH_ACCENTS}'"),
                          literal_column(f"'{_SEARCH_ASCII}'"))


def _delivery_search_terms(search):
    translation = str.maketrans({char: _SEARCH_ASCII[i] if i < len(_SEARCH_ASCII) else ""
                                 for i, char in enumerate(_SEARCH_ACCENTS)})
    normalized = unicodedata.normalize("NFC", search).lower().translate(translation)
    return list(dict.fromkeys(normalized.split()))


def _admin_text_order_ids(db, empresa_id, sucursal_id, search):
    orders = db.query(Pedido.idPedido.label("pedido_id")).filter(Pedido.empresaID == int(empresa_id))
    if sucursal_id is not None:
        orders = orders.filter(Pedido.sucursalID == int(sucursal_id))
    deliveries = orders.join(Entrega, and_(Entrega.pedidoID == Pedido.idPedido,
                                           Entrega.empresaID == Pedido.empresaID))
    deliveries = deliveries.filter(Entrega.idEntrega == current_delivery_id(db))
    if sucursal_id is not None:
        deliveries = deliveries.filter(func.coalesce(Entrega.sucursalID, Pedido.sucursalID) == int(sucursal_id))
    clients = orders.join(Cliente, and_(Cliente.idCliente == Pedido.clienteID,
                                        Cliente.empresaID == Pedido.empresaID))
    details = orders.join(PedidoDetalle, and_(PedidoDetalle.pedidoID == Pedido.idPedido,
                                              PedidoDetalle.empresaID == Pedido.empresaID,
                                              PedidoDetalle.sucursalID == Pedido.sucursalID))
    products = details.join(Producto, and_(Producto.idProducto == PedidoDetalle.productoID,
                                          Producto.empresaID == Pedido.empresaID))
    couriers = deliveries.join(Domiciliario, and_(Domiciliario.idDomiciliario == Entrega.domiciliarioID,
                                                 Domiciliario.empresaID == Pedido.empresaID))
    locations = _with_location_joins(deliveries, Entrega, Pedido)
    zones = locations.join(Zona, Zona.idZona == Barrio.zonaID)
    states = deliveries.join(EstadoEntrega, EstadoEntrega.idEstadoEntrega == Entrega.estadoEntregaID)
    sources = ((orders, Pedido), (deliveries, Entrega), (clients, Cliente),
               (products, Producto), (details, PedidoDetalle), (couriers, Domiciliario),
               (locations, Barrio), (zones, Zona), (states, EstadoEntrega))
    result = orders
    for term in _delivery_search_terms(search):
        # Each term may match a different field/table. Separate UNION branches
        # allow the planner to use each table's trigram index, without ranking
        # or downloading the delivery history. LIKE metacharacters are literal.
        pattern = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        matches = union_all(*(query.filter(_delivery_search_document(model).like(pattern, escape="\\")).statement
                              for query, model in sources))
        result = result.filter(Pedido.idPedido.in_(matches))
    return result


def _admin_delivery_ids(db, empresa_id, sucursal_id, search):
    if not search or not search.strip():
        return _latest_entrega_id_subquery(db, empresa_id)
    # Select the order first using its tenant/branch number index, then look up
    # only its latest attempt. Do not rank the tenant's entire delivery history.
    term = search.strip().removeprefix("#")
    orders = db.query(
        Pedido.idPedido.label("pedido_id"),
        current_delivery_id(db).label("entrega_id"),
    ).filter(Pedido.empresaID == int(empresa_id))
    if sucursal_id is not None:
        orders = orders.filter(Pedido.sucursalID == int(sucursal_id))
    if re.fullmatch(r"[0-9]+", term) and int(term) <= 9223372036854775807:
        exact = orders.filter(Pedido.numeroPedido == int(term))
        # A single indexed existence probe preserves precedence for an exact
        # order number. A numeric phone without an order match uses text search.
        if exact.with_entities(Pedido.idPedido).first() is not None:
            return exact.subquery()
    return orders.filter(Pedido.idPedido.in_(
        _admin_text_order_ids(db, empresa_id, sucursal_id, search).statement
    )).subquery()


@router.get("", response_model=DomicilioAdminListResponse)
def listar_admin(
    empresa_id: int = Query(..., alias="empresaID"),
    sucursal_id: int | None = Query(None, alias="sucursalID"),
    filtro: str = Query("hoy"),
    fecha: date = Query(default_factory=colombia_today),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
    search: Annotated[str | None, Query(alias="q", max_length=200)] = None,
):
    assert_same_empresa(auth, empresa_id)
    _assert_sucursal_empresa(db, empresa_id, sucursal_id)
    estado_para_entrega = produccion_service.estado_produccion_id(db, produccion_service.ESTADO_PARA_ENTREGA)
    latest_entrega_sq = _admin_delivery_ids(db, empresa_id, sucursal_id, search)
    entrega_actual = aliased(Entrega)

    q = (
        db.query(entrega_actual, Pedido, Cliente, Produccion, Domiciliario, Barrio, null().label("zona"))
        .join(latest_entrega_sq, latest_entrega_sq.c.entrega_id == entrega_actual.idEntrega)
        .join(Pedido, and_(Pedido.idPedido == entrega_actual.pedidoID, Pedido.empresaID == entrega_actual.empresaID))
        .join(Cliente, and_(Cliente.idCliente == Pedido.clienteID, Cliente.empresaID == Pedido.empresaID))
        .outerjoin(EstadoPedido, EstadoPedido.idEstadoPedido == Pedido.estadoPedidoID)
        .outerjoin(Produccion, and_(Produccion.idProduccion == entrega_actual.produccionID, Produccion.empresaID == entrega_actual.empresaID))
        .outerjoin(Domiciliario, and_(Domiciliario.idDomiciliario == entrega_actual.domiciliarioID, Domiciliario.empresaID == entrega_actual.empresaID))
        .filter(
            entrega_actual.empresaID == int(empresa_id),
            func.upper(func.coalesce(EstadoPedido.nombreEstado, "")) != "CREADO",
            _pedido_producciones_para_entrega_condition(Pedido, estado_para_entrega),
            _not_store_pickup_condition(entrega_actual),
        )
    )

    q = _with_location_joins(q, entrega_actual, Pedido)

    if sucursal_id is not None:
        q = q.filter(func.coalesce(entrega_actual.sucursalID, Pedido.sucursalID) == int(sucursal_id))

    estado_filtro = domicilio_service.estado_from_filtro(filtro)
    if estado_filtro:
        q = q.filter(
            entrega_actual.estadoEntregaID == domicilio_service.resolve_estado_entrega_id(db, estado_filtro)
        )

    rango = domicilio_service.filtro_rango_fecha(filtro, fecha)
    if rango:
        start, end = rango
        q = q.filter(
            func.coalesce(
                entrega_actual.reprogramadaPara,
                entrega_actual.fechaEntregaProgramada,
                entrega_actual.fechaEntrega,
            ).between(start, end)
        )

    rows = q.order_by(
        func.coalesce(
            entrega_actual.reprogramadaPara,
            entrega_actual.fechaEntregaProgramada,
            entrega_actual.fechaEntrega,
        ).asc()
    ).all()

    items: list[DomicilioAdminItem] = []
    for entrega, pedido, cliente, produccion, domiciliario, barrio, zona in rows:
        estado = domicilio_service.estado_norm(entrega.estadoEntregaID)
        lat_destino, lng_destino = domicilio_service.payload_destino_lat_lng(entrega)
        lat, lng = domicilio_service.payload_lat_lng(entrega)
        items.append(
            DomicilioAdminItem(
                idEntrega=int(entrega.idEntrega),
                produccionID=(int(entrega.produccionID) if entrega.produccionID else None),
                pedidoID=int(pedido.idPedido),
                numeroPedido=_numero_pedido_api(pedido),
                codigoPedido=(str(pedido.codigoPedido) if pedido.codigoPedido else None),
                cliente=str(cliente.nombreCompleto or "Cliente"),
                destinatario=str(entrega.destinatario or "") or None,
                telefonoDestino=str(entrega.telefonoDestino or "") or None,
                direccion=str(entrega.direccion or "") or None,
                **_location_payload(entrega, barrio, zona),
                observacion=(str(entrega.observacionGeneral or entrega.observaciones or "").strip() or None),
                horaEntrega=str(entrega.rangoHora or "") or None,
                fechaEntregaProgramada=(entrega.reprogramadaPara or entrega.fechaEntregaProgramada or entrega.fechaEntrega),
                domiciliarioID=(int(entrega.domiciliarioID) if entrega.domiciliarioID else None),
                domiciliario=(str(domiciliario.nombre or "") if domiciliario else None),
                estado=estado,
                estadoProduccion=_estado_produccion_delivery(),
                estado_produccion=_estado_produccion_delivery(),
                intentoNumero=max(int(entrega.intentoNumero or 1), 1),
                tiempoRestanteHoras=domicilio_service.tiempo_restante_horas(entrega),
                prioridad=(str(produccion.prioridad or "") if produccion and produccion.prioridad else None),
                latitudDestino=lat_destino,
                longitudDestino=lng_destino,
                latitudEntrega=lat,
                longitudEntrega=lng,
            )
        )

    items = sort_operativo(
        items,
        due_at=lambda item: item.fechaEntregaProgramada,
        priority=lambda item: item.prioridad,
    )
    return DomicilioAdminListResponse(items=items, total=len(items))


@router.patch(
    "/pedidos/{pedido_id}/trazabilidad",
    response_model=DomicilioTrazabilidadCorreccionResponse,
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
def corregir_trazabilidad_pedido(
    pedido_id: int,
    payload: DomicilioTrazabilidadCorreccionRequest,
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    _assert_admin_can_correct_trazabilidad(auth)

    motivo = str(payload.motivo or "").strip()
    if not motivo:
        raise _err(
            "DOMICILIO_TRAZABILIDAD_MOTIVO_REQUIRED",
            "El motivo de la correccion es obligatorio",
            status_code=422,
        )

    estado = _estado_trazabilidad_norm(payload.estado)
    if estado not in _TRAZABILIDAD_ORDER:
        raise _err(
            "DOMICILIO_TRAZABILIDAD_ESTADO_INVALIDO",
            "Estado no permitido para correccion de trazabilidad de domicilio",
            status_code=400,
        )

    fecha_nueva = _datetime_naive_colombia(payload.fechaEfectiva)
    if fecha_nueva is None:
        raise _err(
            "DOMICILIO_TRAZABILIDAD_FECHA_REQUIRED",
            "La fecha efectiva es obligatoria",
            status_code=422,
        )

    pedido = (
        db.query(Pedido)
        .filter(
            Pedido.idPedido == int(pedido_id),
            Pedido.empresaID == int(auth.empresaID),
        )
        .first()
    )
    if not pedido:
        raise _err("PEDIDO_NOT_FOUND", "Pedido no encontrado", status_code=404)
    assert_same_empresa(auth, int(pedido.empresaID))

    entrega = (
        db.query(Entrega)
        .filter(
            Entrega.pedidoID == int(pedido.idPedido),
            Entrega.empresaID == int(pedido.empresaID),
        )
        .order_by(Entrega.intentoNumero.desc(), Entrega.idEntrega.desc())
        .with_for_update()
        .first()
    )
    if not entrega:
        raise _err("DOMICILIO_NOT_FOUND", "Entrega no encontrada para el pedido", status_code=404)

    producciones = (
        db.query(Produccion)
        .filter(
            Produccion.pedidoID == int(pedido.idPedido),
            Produccion.empresaID == int(pedido.empresaID),
        )
        .with_for_update()
        .all()
    )

    _validate_fecha_coherente_con_entrega(entrega, pedido, fecha_nueva)

    fecha_anterior = None
    if estado == produccion_service.ESTADO_PARA_ENTREGA:
        if not producciones:
            raise _err(
                "DOMICILIO_TRAZABILIDAD_PRODUCCION_NOT_FOUND",
                "No hay registros de produccion para corregir ParaEntrega",
                status_code=404,
            )
        if not any(
            produccion_service.estado_produccion_norm(getattr(produccion, "estado", None), db)
            == produccion_service.ESTADO_PARA_ENTREGA
            for produccion in producciones
        ):
            raise _err(
                "DOMICILIO_TRAZABILIDAD_ESTADO_NO_ALCANZADO",
                "El pedido aun no ha alcanzado el estado ParaEntrega",
                status_code=400,
            )
        fecha_anterior = _latest_para_entrega_timestamp(producciones)
    else:
        estado_actual = domicilio_service.estado_norm(entrega.estadoEntregaID)
        if not _estado_entrega_reached(estado_actual, estado):
            raise _err(
                "DOMICILIO_TRAZABILIDAD_ESTADO_NO_ALCANZADO",
                "No se puede corregir un estado que la entrega aun no ha alcanzado",
                status_code=400,
            )
        field_name = _TRAZABILIDAD_ENTREGA_FIELDS[estado]
        fecha_anterior = _datetime_naive_colombia(getattr(entrega, field_name, None))

    timeline = _build_trazabilidad_timeline(
        entrega,
        producciones,
        estado_target=estado,
        fecha_target=fecha_nueva,
    )
    _validate_trazabilidad_cronologica(timeline)

    fecha_modificacion = colombia_now_naive()
    if estado == produccion_service.ESTADO_PARA_ENTREGA:
        for produccion in producciones:
            if (
                produccion_service.estado_produccion_norm(getattr(produccion, "estado", None), db)
                == produccion_service.ESTADO_PARA_ENTREGA
            ):
                produccion.fechaFinalizacion = fecha_nueva
                produccion.updatedAt = fecha_modificacion
    else:
        setattr(entrega, _TRAZABILIDAD_ENTREGA_FIELDS[estado], fecha_nueva)

    entrega.updatedAt = fecha_modificacion
    _audit_domicilio_action(
        db=db,
        auth=auth,
        entrega=entrega,
        accion="CORRECCION_TRAZABILIDAD",
        estado_anterior=estado,
        estado_nuevo=estado,
        extra={
            "pedidoID": int(pedido.idPedido),
            "estado": estado,
            "fechaAnterior": fecha_anterior.isoformat() if fecha_anterior else None,
            "fechaNueva": fecha_nueva.isoformat(),
            "motivo": motivo,
            "usuarioAdmin": str(getattr(auth, "login", None) or getattr(auth, "nombre", None) or "").strip() or None,
            "fechaModificacion": fecha_modificacion.isoformat(),
        },
    )
    db.commit()

    return DomicilioTrazabilidadCorreccionResponse(
        status="ok",
        pedidoID=int(pedido.idPedido),
        idEntrega=int(entrega.idEntrega),
        estado=estado,
        fechaAnterior=fecha_anterior,
        fechaNueva=fecha_nueva,
        fechaModificacion=fecha_modificacion,
    )


@router.put(
    "/{entrega_id}/asignar",
    response_model=DomicilioActionResponse,
)
def asignar_domiciliario(
    entrega_id: int,
    payload: AsignarDomiciliarioRequest,
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    entrega = _locked_current_entrega(db, int(auth.empresaID), entrega_id)
    assert_same_empresa(auth, int(entrega.empresaID))

    estado_actual = domicilio_service.estado_norm(entrega.estadoEntregaID)
    accion_auditoria = "DESASIGNAR_DOMICILIARIO"
    estado_nuevo = ESTADO_PENDIENTE
    if payload.domiciliarioID is None:
        domicilio_service.assert_transition_allowed_for_empresa(
            db=db,
            empresa_id=int(entrega.empresaID),
            current=estado_actual,
            target=ESTADO_PENDIENTE,
        )
        entrega.domiciliarioID = None
        entrega.fechaAsignacion = None
        entrega.estadoEntregaID = domicilio_service.resolve_estado_entrega_id(db, ESTADO_PENDIENTE)
    else:
        if domicilio_service.is_store_pickup_tipo_entrega(entrega.tipoEntrega):
            raise _err(
                "DOMICILIO_STORE_PICKUP_ASSIGNMENT_NOT_ALLOWED",
                "Los pedidos para recoger en tienda no permiten asignar domiciliario",
                status_code=400,
            )

        domiciliario = db.query(Domiciliario).filter(Domiciliario.idDomiciliario == payload.domiciliarioID, Domiciliario.empresaID == int(entrega.empresaID)).first()
        if not domiciliario or int(domiciliario.empresaID) != int(entrega.empresaID):
            raise _err("DOMICILIO_DOMICILIARIO_INVALID", "Domiciliario inválido para la empresa", status_code=400)

        if entrega.sucursalID and int(domiciliario.sucursalID) != int(entrega.sucursalID):
            raise _err("DOMICILIO_SCOPE_INVALID", "Domiciliario no pertenece a la sucursal de la entrega", status_code=400)

        domicilio_service.assert_domiciliario_capacity(
            db=db,
            empresa_id=int(entrega.empresaID),
            sucursal_id=(int(entrega.sucursalID) if entrega.sucursalID is not None else None),
            domiciliario_id=int(domiciliario.idDomiciliario),
            ignore_entrega_id=int(entrega.idEntrega),
        )
        domicilio_service.assert_transition_allowed_for_empresa(
            db=db,
            empresa_id=int(entrega.empresaID),
            current=estado_actual,
            target=ESTADO_ASIGNADO,
        )

        entrega.domiciliarioID = int(domiciliario.idDomiciliario)
        entrega.fechaAsignacion = colombia_now_naive()
        entrega.estadoEntregaID = domicilio_service.resolve_estado_entrega_id(db, ESTADO_ASIGNADO)
        accion_auditoria = "ASIGNAR_DOMICILIARIO"
        estado_nuevo = ESTADO_ASIGNADO

    entrega.updatedAt = colombia_now_naive()
    _audit_domicilio_action(
        db=db,
        auth=auth,
        entrega=entrega,
        accion=accion_auditoria,
        estado_anterior=estado_actual,
        estado_nuevo=estado_nuevo,
        extra={"domiciliarioID": int(entrega.domiciliarioID) if entrega.domiciliarioID is not None else None},
    )
    if entrega.domiciliarioID is not None:
        whatsapp_service.encolar_notificacion_nuevo_pedido_domiciliario(
            db,
            empresa_id=int(entrega.empresaID),
            pedido_id=int(entrega.pedidoID),
            entrega_id=int(entrega.idEntrega),
            domiciliario_id=int(entrega.domiciliarioID),
        )
    db.commit()

    return DomicilioActionResponse(
        status="ok",
        idEntrega=int(entrega.idEntrega),
        estado=domicilio_service.estado_norm(entrega.estadoEntregaID),
    )


@router.put(
    "/{entrega_id}/tomar",
    response_model=DomicilioActionResponse,
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
def tomar_entrega(
    entrega_id: int,
    payload: TomarEntregaRequest,
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    domiciliario_id = _assert_auth_domiciliario(db, auth)
    entrega = _locked_current_entrega(db, int(auth.empresaID), entrega_id)
    assert_same_empresa(auth, int(entrega.empresaID))

    if not _actor_can_override_delivery(auth):
        # Sin fila = autoasignacion activa por defecto (opt-out); solo bloquea si el admin
        # la desactivo explicitamente.
        config = (
            db.query(EmpresaConfiguracionAsignacion)
            .filter(EmpresaConfiguracionAsignacion.empresaID == int(entrega.empresaID))
            .first()
        )
        if config is not None and not config.asignacionDomicilioActiva:
            raise _err(
                "DOMICILIO_AUTOASIGNACION_DESHABILITADA",
                "Esta floristeria no permite que el domiciliario se autoasigne pedidos",
                status_code=403,
            )

    if domicilio_service.is_store_pickup_tipo_entrega(entrega.tipoEntrega):
        raise _err(
            "DOMICILIO_STORE_PICKUP_TAKE_NOT_ALLOWED",
            "Los pedidos para recoger en tienda no permiten asignar domiciliario",
            status_code=400,
        )

    actual = domicilio_service.estado_norm(entrega.estadoEntregaID)
    if actual not in {ESTADO_PENDIENTE, ESTADO_NO_ENTREGADO}:
        raise _err("DOMICILIO_TRANSITION_INVALID", f"No se puede tomar entrega desde estado {actual}", status_code=400)

    domicilio_service.assert_domiciliario_capacity(
        db=db,
        empresa_id=int(auth.empresaID),
        sucursal_id=(int(entrega.sucursalID) if entrega.sucursalID is not None else None),
        domiciliario_id=domiciliario_id,
    )

    if actual == ESTADO_PENDIENTE:
        domicilio_service.assert_transition_allowed_for_empresa(
            db=db,
            empresa_id=int(entrega.empresaID),
            current=actual,
            target=ESTADO_ASIGNADO,
        )
        assigned_at = colombia_now_naive()
        updated_rows = (
            db.query(Entrega)
            .filter(
                Entrega.idEntrega == int(entrega.idEntrega),
                Entrega.empresaID == int(entrega.empresaID),
                Entrega.domiciliarioID == None,
                Entrega.estadoEntregaID == domicilio_service.resolve_estado_entrega_id(db, ESTADO_PENDIENTE),
            )
            .update(
                {
                    Entrega.domiciliarioID: int(domiciliario_id),
                    Entrega.fechaAsignacion: assigned_at,
                    Entrega.updatedAt: assigned_at,
                    Entrega.estadoEntregaID: domicilio_service.resolve_estado_entrega_id(db, ESTADO_ASIGNADO),
                },
                synchronize_session=False,
            )
        )
        if updated_rows != 1:
            db.rollback()
            raise _err(
                "DOMICILIO_ALREADY_ASSIGNED",
                "La entrega ya fue tomada por otro domiciliario",
                status_code=409,
            )
        entrega.domiciliarioID = int(domiciliario_id)
        entrega.fechaAsignacion = assigned_at
        entrega.updatedAt = assigned_at
        entrega.estadoEntregaID = domicilio_service.resolve_estado_entrega_id(db, ESTADO_ASIGNADO)
        _audit_domicilio_action(
            db=db,
            auth=auth,
            entrega=entrega,
            accion="AUTOASIGNACION",
            estado_anterior=actual,
            estado_nuevo=ESTADO_ASIGNADO,
            extra={"domiciliarioID": int(domiciliario_id)},
        )
        whatsapp_service.encolar_notificacion_nuevo_pedido_domiciliario(
            db,
            empresa_id=int(entrega.empresaID),
            pedido_id=int(entrega.pedidoID),
            entrega_id=int(entrega.idEntrega),
            domiciliario_id=int(domiciliario_id),
        )
        db.commit()
        return DomicilioActionResponse(status="ok", idEntrega=int(entrega.idEntrega), estado=ESTADO_ASIGNADO)

    domicilio_service.assert_transition_allowed_for_empresa(
        db=db,
        empresa_id=int(entrega.empresaID),
        current=actual,
        target=ESTADO_ASIGNADO,
    )

    next_entrega = domicilio_service.create_retry_entrega(
        db=db,
        previous=entrega,
        domiciliario_id=domiciliario_id,
        next_state=ESTADO_ASIGNADO,
    )
    db.flush()
    _audit_domicilio_action(
        db=db,
        auth=auth,
        entrega=next_entrega,
        accion="REINTENTO_ASIGNADO",
        estado_anterior=actual,
        estado_nuevo=ESTADO_ASIGNADO,
        extra={"entregaAnteriorID": int(entrega.idEntrega), "domiciliarioID": int(domiciliario_id)},
    )
    whatsapp_service.encolar_notificacion_nuevo_pedido_domiciliario(
        db,
        empresa_id=int(next_entrega.empresaID),
        pedido_id=int(next_entrega.pedidoID),
        entrega_id=int(next_entrega.idEntrega),
        domiciliario_id=int(domiciliario_id),
    )
    db.commit()
    return DomicilioActionResponse(status="ok", idEntrega=int(next_entrega.idEntrega), estado=ESTADO_ASIGNADO)


@router.put(
    "/{entrega_id}/devolver",
    response_model=DomicilioActionResponse,
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
def devolver_entrega(
    entrega_id: int,
    payload: TomarEntregaRequest,
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    entrega = _locked_current_entrega(db, int(auth.empresaID), entrega_id)
    assert_same_empresa(auth, int(entrega.empresaID))
    _assert_entrega_actor_scope(entrega, auth, db)

    actual = domicilio_service.estado_norm(entrega.estadoEntregaID)
    if actual not in {ESTADO_ASIGNADO, ESTADO_NO_ENTREGADO}:
        raise _err(
            "DOMICILIO_DEVOLVER_INVALID",
            f"No se puede devolver entrega desde estado {actual}",
            status_code=400,
        )

    entrega.domiciliarioID = None
    entrega.fechaAsignacion = None
    entrega.fechaSalida = None
    entrega.estadoEntregaID = domicilio_service.resolve_estado_entrega_id(db, ESTADO_PENDIENTE)
    entrega.updatedAt = colombia_now_naive()
    _audit_domicilio_action(
        db=db,
        auth=auth,
        entrega=entrega,
        accion="DEVOLUCION",
        estado_anterior=actual,
        estado_nuevo=ESTADO_PENDIENTE,
        extra={"motivoPrevio": str(getattr(entrega, "motivoNoEntregado", None) or "").strip() or None},
    )
    db.commit()

    return DomicilioActionResponse(status="ok", idEntrega=int(entrega.idEntrega), estado=ESTADO_PENDIENTE)


@router.put(
    "/{entrega_id}/en-ruta",
    response_model=DomicilioActionResponse,
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
def marcar_en_ruta(
    entrega_id: int,
    payload: MarcarEnRutaRequest,
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    entrega = _locked_current_entrega(db, int(auth.empresaID), entrega_id)
    assert_same_empresa(auth, int(entrega.empresaID))
    _assert_entrega_actor_scope(entrega, auth, db)

    actual = domicilio_service.estado_norm(entrega.estadoEntregaID)
    domicilio_service.assert_transition_allowed_for_empresa(
        db=db,
        empresa_id=int(entrega.empresaID),
        current=actual,
        target=ESTADO_EN_RUTA,
    )

    if not entrega.domiciliarioID:
        raise _err("DOMICILIO_DOMICILIARIO_REQUIRED", "Debes asignar un domiciliario antes de salir a ruta", status_code=400)

    entrega.estadoEntregaID = domicilio_service.resolve_estado_entrega_id(db, ESTADO_EN_RUTA)
    entrega.fechaSalida = colombia_now_naive()
    entrega.updatedAt = colombia_now_naive()
    _audit_domicilio_action(
        db=db,
        auth=auth,
        entrega=entrega,
        accion="EN_RUTA",
        estado_anterior=actual,
        estado_nuevo=ESTADO_EN_RUTA,
        extra={"fechaSalida": entrega.fechaSalida.isoformat() if entrega.fechaSalida else None},
    )
    db.commit()

    return DomicilioActionResponse(status="ok", idEntrega=int(entrega.idEntrega), estado=ESTADO_EN_RUTA)


def _marcar_entregado_impl(
    entrega_id: int,
    usuarioCambio: str,
    firmaNombre: str | None,
    firmaDocumento: str | None,
    firmaImagenUrl: str | None,
    evidenciaFotoUrl: str | None,
    latitudEntrega: float | None,
    longitudEntrega: float | None,
    observaciones: str | None,
    firmaImagen: UploadFile | None,
    evidenciaFoto: UploadFile | None,
    db: Session,
    auth,
    *,
    accion_auditoria: str = "ENTREGADO",
    requiere_novedad: bool = False,
) -> DomicilioActionResponse:
    entrega = _locked_current_entrega(db, int(auth.empresaID), entrega_id)
    assert_same_empresa(auth, int(entrega.empresaID))
    _assert_entrega_actor_scope(entrega, auth, db)

    actual = domicilio_service.estado_norm(entrega.estadoEntregaID)
    if requiere_novedad and actual != ESTADO_NO_ENTREGADO:
        raise _err(
            "DOMICILIO_NOVEDAD_REQUIRED",
            "Solo se pueden resolver novedades en entregas no entregadas",
            status_code=400,
        )
    resuelve_novedad = actual == ESTADO_NO_ENTREGADO
    domicilio_service.assert_transition_allowed_for_empresa(
        db=db,
        empresa_id=int(entrega.empresaID),
        current=actual,
        target=ESTADO_ENTREGADO,
        strict=requiere_novedad,
    )
    if not resuelve_novedad:
        if latitudEntrega is None:
            raise _err("DOMICILIO_LATITUD_REQUIRED", "latitudEntrega es requerida para marcar entregado", status_code=422)
        if longitudEntrega is None:
            raise _err("DOMICILIO_LONGITUD_REQUIRED", "longitudEntrega es requerida para marcar entregado", status_code=422)

    entrega.estadoEntregaID = domicilio_service.resolve_estado_entrega_id(db, ESTADO_ENTREGADO)
    entrega.fechaEntrega = colombia_now_naive()
    if str(firmaNombre or "").strip():
        entrega.firmaNombre = str(firmaNombre).strip()
    if str(firmaDocumento or "").strip():
        entrega.firmaDocumento = str(firmaDocumento).strip()
    if firmaImagen is not None:
        entrega.firmaImagenUrl = _save_upload_file(firmaImagen)
    elif firmaImagenUrl:
        entrega.firmaImagenUrl = firmaImagenUrl.strip()
    entrega.evidenciaFotoUrl = _save_upload_file(evidenciaFoto) or (evidenciaFotoUrl.strip() if evidenciaFotoUrl else None)
    if latitudEntrega is not None:
        entrega.latitudEntrega = latitudEntrega
    if longitudEntrega is not None:
        entrega.longitudEntrega = longitudEntrega
    entrega.observaciones = (observaciones or "").strip() or entrega.observaciones
    entrega.updatedAt = colombia_now_naive()
    _audit_domicilio_action(
        db=db,
        auth=auth,
        entrega=entrega,
        accion=accion_auditoria,
        estado_anterior=actual,
        estado_nuevo=ESTADO_ENTREGADO,
        extra={
            "usuarioCambio": str(usuarioCambio or "").strip(),
            "firmaNombre": str(getattr(entrega, "firmaNombre", "") or "").strip() or None,
            "firmaDocumento": str(getattr(entrega, "firmaDocumento", "") or "").strip() or None,
            "evidenciaFotoUrl": entrega.evidenciaFotoUrl,
            "observaciones": str(observaciones or "").strip() or None,
            "resuelveNovedad": resuelve_novedad,
            "accionResolucion": "entregar" if resuelve_novedad else None,
        },
    )
    # Encola (idempotente) la notificacion de WhatsApp de pedido entregado en la MISMA
    # transaccion: se crea si y solo si esta confirmacion de entrega realmente se guarda.
    # El envio real lo hace el job de fondo (app/jobs/whatsapp_dispatch_job.py), nunca esta
    # peticion -- ver pendientes/Mejoras/whatsapp-notificacion-entregado-decisiones.md.
    whatsapp_service.encolar_notificacion_entregado(
        db,
        empresa_id=int(entrega.empresaID),
        pedido_id=int(entrega.pedidoID),
        entrega_id=int(entrega.idEntrega),
    )
    db.commit()

    return DomicilioActionResponse(status="ok", idEntrega=int(entrega.idEntrega), estado=ESTADO_ENTREGADO)


@router.put(
    "/{entrega_id}/entregado",
    response_model=DomicilioActionResponse,
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
def marcar_entregado(
    entrega_id: int,
    usuarioCambio: str = Form(...),
    firmaNombre: str | None = Form(None),
    firmaDocumento: str | None = Form(None),
    firmaImagenUrl: str | None = Form(None),
    evidenciaFotoUrl: str | None = Form(None),
    latitudEntrega: float | None = Form(None),
    longitudEntrega: float | None = Form(None),
    observaciones: str | None = Form(None),
    firmaImagen: UploadFile | None = File(None),
    evidenciaFoto: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    return _marcar_entregado_impl(
        entrega_id=entrega_id,
        usuarioCambio=usuarioCambio,
        firmaNombre=firmaNombre,
        firmaDocumento=firmaDocumento,
        firmaImagenUrl=firmaImagenUrl,
        evidenciaFotoUrl=evidenciaFotoUrl,
        latitudEntrega=latitudEntrega,
        longitudEntrega=longitudEntrega,
        observaciones=observaciones,
        firmaImagen=firmaImagen,
        evidenciaFoto=evidenciaFoto,
        db=db,
        auth=auth,
    )


@router.put(
    "/{entrega_id}/resolver-novedad",
    response_model=DomicilioActionResponse,
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
def resolver_novedad(
    entrega_id: int,
    usuarioCambio: str = Form(...),
    observaciones: str | None = Form(None),
    evidenciaFotoUrl: str | None = Form(None),
    latitudEntrega: float | None = Form(None),
    longitudEntrega: float | None = Form(None),
    firmaNombre: str | None = Form(None),
    firmaDocumento: str | None = Form(None),
    firmaImagenUrl: str | None = Form(None),
    firmaImagen: UploadFile | None = File(None),
    evidenciaFoto: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
    accion: Annotated[Literal["entregar", "nuevo_intento", "devolver_disponibles"], Form()] = "entregar",
    reprogramarPara: Annotated[datetime | None, Form()] = None,
):
    observaciones = str(observaciones or "").strip()
    if not observaciones:
        raise _err("DOMICILIO_OBSERVACION_REQUIRED", "La observacion de resolucion es requerida", status_code=422)
    if accion != "entregar":
        return _resolver_novedad_operativa(entrega_id, accion, observaciones, reprogramarPara, db, auth)
    return _marcar_entregado_impl(
        entrega_id=entrega_id,
        usuarioCambio=usuarioCambio,
        firmaNombre=firmaNombre,
        firmaDocumento=firmaDocumento,
        firmaImagenUrl=firmaImagenUrl,
        evidenciaFotoUrl=evidenciaFotoUrl,
        latitudEntrega=latitudEntrega,
        longitudEntrega=longitudEntrega,
        observaciones=observaciones,
        firmaImagen=firmaImagen,
        evidenciaFoto=evidenciaFoto,
        db=db,
        auth=auth,
        accion_auditoria="RESOLVER_NOVEDAD",
        requiere_novedad=True,
    )


def _resolver_novedad_operativa(entrega_id, accion, observaciones, reprogramar_para, db, auth):
    entrega = _locked_current_entrega(db, int(auth.empresaID), entrega_id)
    assert_same_empresa(auth, int(entrega.empresaID))
    _assert_entrega_actor_scope(entrega, auth, db)
    actual = domicilio_service.estado_norm(entrega.estadoEntregaID)
    if actual != ESTADO_NO_ENTREGADO:
        raise _err("DOMICILIO_NOVEDAD_REQUIRED", "Solo se pueden resolver novedades en entregas no entregadas", status_code=400)
    if accion not in {"nuevo_intento", "devolver_disponibles"}:
        raise _err("DOMICILIO_ACCION_INVALID", "Accion de resolucion invalida", status_code=422)
    domiciliario_id = entrega.domiciliarioID if accion == "nuevo_intento" else None
    destino = ESTADO_ASIGNADO if domiciliario_id is not None else ESTADO_PENDIENTE
    domicilio_service.assert_transition_allowed_for_empresa(
        db=db, empresa_id=int(auth.empresaID), current=actual, target=destino, strict=True,
    )
    if domiciliario_id is not None:
        domicilio_service.assert_domiciliario_capacity(
            db=db, empresa_id=int(auth.empresaID), sucursal_id=entrega.sucursalID,
            domiciliario_id=int(domiciliario_id),
        )
    anterior_domiciliario = entrega.domiciliarioID
    resultado = entrega
    if accion == "nuevo_intento":
        resultado = domicilio_service.create_retry_entrega(
            db=db, previous=entrega, domiciliario_id=domiciliario_id, next_state=destino,
        )
        if reprogramar_para is not None:
            resultado.fechaEntregaProgramada = reprogramar_para
            resultado.reprogramadaPara = reprogramar_para
        resultado.observaciones = observaciones
        db.flush()
    else:
        entrega.estadoEntregaID = domicilio_service.resolve_estado_entrega_id(db, destino)
        entrega.domiciliarioID = None
        entrega.fechaAsignacion = None
        entrega.fechaSalida = None
        entrega.observaciones = observaciones
        if reprogramar_para is not None:
            entrega.reprogramadaPara = reprogramar_para
    entrega.updatedAt = colombia_now_naive()
    _audit_domicilio_action(
        db=db, auth=auth, entrega=entrega, accion="RESOLVER_NOVEDAD",
        estado_anterior=actual, estado_nuevo=destino,
        extra={"accionResolucion": accion, "observaciones": observaciones,
               "nuevaEntregaID": int(resultado.idEntrega) if resultado is not entrega else None,
               "domiciliarioAnteriorID": anterior_domiciliario,
               "reprogramarPara": reprogramar_para.isoformat() if reprogramar_para else None},
    )
    if resultado is not entrega and domiciliario_id is not None:
        whatsapp_service.encolar_notificacion_nuevo_pedido_domiciliario(
            db, empresa_id=int(auth.empresaID), pedido_id=int(entrega.pedidoID),
            entrega_id=int(resultado.idEntrega), domiciliario_id=int(domiciliario_id),
        )
    db.commit()
    return DomicilioActionResponse(status="ok", idEntrega=int(resultado.idEntrega), estado=destino)


@router.put(
    "/{entrega_id}/no-entregado",
    response_model=DomicilioActionResponse,
    dependencies=[Depends(require_module_access("domicilios", "puedeVer"))],
)
def marcar_no_entregado(
    entrega_id: int,
    payload: MarcarNoEntregadoRequest,
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    entrega = _locked_current_entrega(db, int(auth.empresaID), entrega_id)
    assert_same_empresa(auth, int(entrega.empresaID))
    _assert_entrega_actor_scope(entrega, auth, db)

    actual = domicilio_service.estado_norm(entrega.estadoEntregaID)
    domicilio_service.assert_transition_allowed_for_empresa(
        db=db,
        empresa_id=int(entrega.empresaID),
        current=actual,
        target=ESTADO_NO_ENTREGADO,
    )

    entrega.estadoEntregaID = domicilio_service.resolve_estado_entrega_id(db, ESTADO_NO_ENTREGADO)
    entrega.motivoNoEntregado = payload.motivo.strip()
    entrega.observaciones = (payload.observaciones or "").strip() or entrega.observaciones
    entrega.reprogramadaPara = payload.reprogramarPara
    entrega.updatedAt = colombia_now_naive()
    _audit_domicilio_action(
        db=db,
        auth=auth,
        entrega=entrega,
        accion="NO_ENTREGADO",
        estado_anterior=actual,
        estado_nuevo=ESTADO_NO_ENTREGADO,
        extra={
            "motivo": entrega.motivoNoEntregado,
            "observaciones": str(payload.observaciones or "").strip() or None,
            "reprogramarPara": payload.reprogramarPara.isoformat() if payload.reprogramarPara else None,
        },
    )
    db.commit()

    return DomicilioActionResponse(status="ok", idEntrega=int(entrega.idEntrega), estado=ESTADO_NO_ENTREGADO)


@router.get("/novedades", response_model=DomicilioNovedadesResponse)
def listar_novedades(
    estado: Literal["abierta", "resuelta"] | None = None,
    pedidoID: int | None = None,
    sucursalID: int | None = None,
    limite: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    empresa_id = int(auth.empresaID)
    _assert_sucursal_empresa(db, empresa_id, sucursalID)
    domiciliario_id = None
    if not _actor_can_override_delivery(auth):
        domiciliario_id = _domiciliario_id_for_auth(db, auth)
        if str(getattr(auth, "rol", "")).strip().lower() == "domiciliario" and domiciliario_id is None:
            raise _err("DOMICILIO_SCOPE_INVALID", "Domiciliario no identificado", status_code=403)
    _ensure_domicilio_auditoria_table(db)
    # Each report is a historical incident; correlate its first explicit resolution
    # before the next report, by audit ID (timestamps can be equal in a transaction).
    base_sql = """
        WITH reportes AS (
            SELECT a.*,
                   LEAD(a.id_audit) OVER (PARTITION BY a.empresa_id, a.entrega_id ORDER BY a.id_audit) AS siguiente
            FROM petalops.domicilio_auditoria a
            WHERE a.empresa_id = :empresa AND a.accion IN ('NO_ENTREGADO', 'MARCAR_NO_ENTREGADO')
        ), novedades AS (
            SELECT a.*, r.actor_login AS resuelta_por, r.created_at AS resuelta_en,
                   r.detalle_json AS resolucion_json, r.accion AS resolucion_accion,
                   CASE WHEN r.id_audit IS NULL THEN 'abierta' ELSE 'resuelta' END AS estado
            FROM reportes a
            LEFT JOIN LATERAL (
                SELECT b.* FROM petalops.domicilio_auditoria b
                WHERE b.empresa_id = :empresa AND b.pedido_id = a.pedido_id
                  AND b.id_audit > a.id_audit
                  AND (a.siguiente IS NULL OR b.id_audit < a.siguiente)
                  AND (b.entrega_id = a.entrega_id OR
                       (b.accion = 'REINTENTO_ASIGNADO' AND
                        b.detalle_json::jsonb ->> 'entregaAnteriorID' = a.entrega_id::text))
                  AND b.accion IN ('RESOLVER_NOVEDAD', 'ENTREGADO', 'DEVOLUCION', 'REINTENTO_ASIGNADO')
                ORDER BY b.id_audit LIMIT 1
            ) r ON TRUE
            WHERE (:pedido IS NULL OR a.pedido_id = :pedido)
              AND (:sucursal IS NULL OR a.sucursal_id = :sucursal)
              AND (:domiciliario IS NULL OR a.domiciliario_id = :domiciliario)
        )
    """
    params = {"empresa": empresa_id, "pedido": pedidoID, "sucursal": sucursalID,
              "domiciliario": domiciliario_id, "estado": estado, "limite": limite, "offset": offset}
    counts = db.execute(text(base_sql + """
        SELECT COUNT(*) FILTER (WHERE estado = 'abierta') AS abiertas,
               COUNT(*) FILTER (WHERE estado = 'resuelta') AS resueltas
        FROM novedades
    """), params).mappings().one()
    rows = db.execute(text(base_sql + """
        SELECT * FROM novedades WHERE (:estado IS NULL OR estado = :estado)
        ORDER BY id_audit DESC LIMIT :limite OFFSET :offset
    """), params).mappings().all()
    items = []
    for row in rows:
        reporte = _parse_audit_detail(row["detalle_json"]) or {}
        resolucion = _parse_audit_detail(row["resolucion_json"]) or {}
        items.append(DomicilioNovedadItem(
            idNovedad=row["id_audit"], pedidoID=row["pedido_id"], idEntrega=row["entrega_id"],
            domiciliarioID=row["domiciliario_id"], estado=row["estado"],
            motivo=reporte.get("motivo"), observaciones=reporte.get("observaciones"),
            reportadaPor=row["actor_login"], reportadaEn=row["created_at"],
            accionResolucion=resolucion.get("accionResolucion") or row["resolucion_accion"],
            observacionResolucion=resolucion.get("observaciones") or resolucion.get("solucion"),
            resueltaPor=row["resuelta_por"], resueltaEn=row["resuelta_en"],
            nuevaEntregaID=resolucion.get("nuevaEntregaID"),
        ))
    abiertas, resueltas = int(counts["abiertas"]), int(counts["resueltas"])
    return DomicilioNovedadesResponse(items=items, abiertas=abiertas, resueltas=resueltas,
                                    total=abiertas if estado == "abierta" else resueltas if estado == "resuelta" else abiertas + resueltas)


@router.get("/mis-entregas", response_model=DomicilioCourierListResponse)
def listar_mis_entregas(
    empresa_id: int = Query(..., alias="empresaID"),
    sucursal_id: int | None = Query(None, alias="sucursalID"),
    domiciliario_id: int = Query(..., alias="domiciliarioID"),
    fecha: date = Query(default_factory=colombia_today),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_sucursal_empresa(db, empresa_id, sucursal_id)

    rows = _build_mis_entregas_query(db, empresa_id, sucursal_id, domiciliario_id, fecha).all()
    items = _build_courier_cards_with_images(db, empresa_id, rows)
    items = sort_operativo(
        items,
        due_at=lambda item: item.fechaEntregaProgramada,
        priority=lambda item: item.prioridad,
    )
    return DomicilioCourierListResponse(items=items, total=len(items))


@router.get("/mis-pedidos", response_model=DomicilioCourierListResponse)
def listar_mis_pedidos(
    empresa_id: int = Query(..., alias="empresaID"),
    sucursal_id: int | None = Query(None, alias="sucursalID"),
    fecha: date = Query(default_factory=colombia_today),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_sucursal_empresa(db, empresa_id, sucursal_id)
    domiciliario_id = _assert_auth_domiciliario(db, auth)

    rows = _build_mis_entregas_query(db, empresa_id, sucursal_id, domiciliario_id, fecha).all()
    items = _build_courier_cards_with_images(db, empresa_id, rows)
    items = sort_operativo(
        items,
        due_at=lambda item: item.fechaEntregaProgramada,
        priority=lambda item: item.prioridad,
    )
    return DomicilioCourierListResponse(items=items, total=len(items))


@router.get("/pedidos-disponibles", response_model=DomicilioCourierListResponse)
def listar_pedidos_disponibles(
    empresa_id: int = Query(..., alias="empresaID"),
    sucursal_id: int | None = Query(None, alias="sucursalID"),
    fecha: date = Query(default_factory=colombia_today),
    latitud: float | None = Query(None),
    longitud: float | None = Query(None),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_sucursal_empresa(db, empresa_id, sucursal_id)
    domiciliario_id = _assert_auth_domiciliario(db, auth)

    rows = _build_pedidos_disponibles_query(db, empresa_id, sucursal_id, domiciliario_id, fecha).all()

    items: list[DomicilioCourierCard] = []
    unpacked_rows = [_unpack_delivery_row(row) for row in rows]
    detalle_id_to_pedido_id = {
        int(produccion.pedidoDetalleID): int(pedido.idPedido)
        for _entrega, pedido, _cliente, produccion, _barrio, _zona in unpacked_rows
        if produccion and getattr(produccion, "pedidoDetalleID", None) is not None
    }
    try:
        product_by_pedido = _pedido_product_payload_map(
            db,
            empresa_id,
            [int(pedido.idPedido) for _entrega, pedido, _cliente, _produccion, _barrio, _zona in unpacked_rows],
            detalle_id_to_pedido_id=detalle_id_to_pedido_id,
        )
    except SQLAlchemyError:
        domicilios_logger.error("No fue posible enriquecer pedidos disponibles con productos. empresa_id=%s", empresa_id, exc_info=True)
        product_by_pedido = {}
    for entrega, pedido, cliente, produccion, barrio, zona in unpacked_rows:
        product_payload = product_by_pedido.get(int(pedido.idPedido), {})
        lat_destino, lng_destino = domicilio_service.payload_destino_lat_lng(entrega)
        items.append(
            _build_courier_card(
                entrega,
                pedido,
                cliente,
                produccion,
                barrio,
                zona,
                distancia_km=domicilio_service.haversine_distance_km(latitud, longitud, lat_destino, lng_destino),
                image_url=product_payload.get("imageUrl"),
                arreglo=product_payload.get("arreglo"),
                productos=product_payload.get("productos") or [],
            )
        )

    if latitud is not None and longitud is not None:
        items.sort(
            key=lambda item: (
                item.distanciaKm if item.distanciaKm is not None else float("inf"),
                item.fechaEntregaProgramada or datetime.max,
            )
        )
    else:
        items = sort_operativo(
            items,
            due_at=lambda item: item.fechaEntregaProgramada,
            priority=lambda item: item.prioridad,
        )

    return DomicilioCourierListResponse(items=items, total=len(items))


@router.get("/pedidos/disponibles", response_model=list[PedidoDisponibleItem])
def listar_pedidos_disponibles_api(
    empresa_id: int = Query(..., alias="empresaID"),
    sucursal_id: int | None = Query(None, alias="sucursalID"),
    fecha: date | None = Query(None),
    fecha_desde: date | None = Query(None, alias="fechaDesde"),
    fecha_hasta: date | None = Query(None, alias="fechaHasta"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, alias="pageSize", ge=1, le=200),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_sucursal_empresa(db, empresa_id, sucursal_id)

    start, end = _fecha_rango(fecha, fecha_desde, fecha_hasta)
    rows = (
        _build_pedidos_sin_asignar_query(
            db=db,
            empresa_id=empresa_id,
            sucursal_id=sucursal_id,
            fecha_desde=start,
            fecha_hasta=end,
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    unpacked_rows = [_unpack_delivery_row(row) for row in rows]
    detalle_id_to_pedido_id = {
        int(produccion.pedidoDetalleID): int(pedido.idPedido)
        for _entrega, pedido, _cliente, produccion, _barrio, _zona in unpacked_rows
        if produccion and getattr(produccion, "pedidoDetalleID", None) is not None
    }
    try:
        product_by_pedido = _pedido_product_payload_map(
            db,
            empresa_id,
            [int(pedido.idPedido) for _entrega, pedido, _cliente, _produccion, _barrio, _zona in unpacked_rows],
            detalle_id_to_pedido_id=detalle_id_to_pedido_id,
        )
    except SQLAlchemyError:
        domicilios_logger.error("No fue posible enriquecer pedidos disponibles API con productos. empresa_id=%s", empresa_id, exc_info=True)
        product_by_pedido = {}
    items: list[PedidoDisponibleItem] = []
    for entrega, pedido, cliente, produccion, barrio, zona in unpacked_rows:
        product_payload = product_by_pedido.get(int(pedido.idPedido), {})
        image_url = product_payload.get("imageUrl")
        arreglo = product_payload.get("arreglo")
        productos = product_payload.get("productos") or []
        lat_destino, lng_destino = domicilio_service.payload_destino_lat_lng(entrega)
        location = _location_payload(entrega, barrio, zona)
        items.append(
            PedidoDisponibleItem(
                id=int(pedido.idPedido),
                idEntrega=int(entrega.idEntrega),
                pedidoID=int(pedido.idPedido),
                produccionID=(int(entrega.produccionID) if entrega.produccionID is not None else None),
                numeroPedido=_numero_pedido_api(pedido),
                codigoPedido=(str(pedido.codigoPedido).strip() if pedido.codigoPedido else None),
                arreglo=arreglo,
                nombreArreglo=arreglo,
                producto=arreglo,
                productos=productos,
                imageUrl=image_url,
                imagenUrl=image_url,
                imagenProductoUrl=image_url,
                cliente=str((cliente.nombreCompleto if cliente else None) or "Cliente"),
                destinatario=str(entrega.destinatario or "") or None,
                telefonoDestino=str(entrega.telefonoDestino or "") or None,
                telefonoDestinatario=str(entrega.telefonoDestino or "") or None,
                celularDestinatario=str(entrega.telefonoDestino or "") or None,
                direccion=(str(entrega.direccion).strip() if entrega.direccion else None),
                mensaje=str(entrega.mensaje or "") or None,
                observacion=(str(entrega.observacionGeneral or entrega.observaciones or "").strip() or None),
                horaEntrega=_hora_entrega_hhmm(entrega),
                fechaEntregaProgramada=_fecha_entrega_programada(entrega),
                barrioId=location["barrioId"],
                nombreBarrio=location["nombreBarrio"],
                barrio=location["barrio"],
                zonaId=location["zonaId"],
                nombreZona=location["nombreZona"],
                zona=location["zona"],
                estado=_estado_api(entrega),
                estadoProduccion=_estado_produccion_delivery(),
                estado_produccion=_estado_produccion_delivery(),
                prioridad=(str(produccion.prioridad or "") if produccion and produccion.prioridad else None),
                latitudDestino=lat_destino,
                longitudDestino=lng_destino,
            )
        )
    return items


@router.get("/contadores", response_model=DomicilioContadoresResponse)
def obtener_contadores_domicilio(
    empresa_id: int = Query(..., alias="empresaID"),
    sucursal_id: int | None = Query(None, alias="sucursalID"),
    fecha: date | None = Query(None),
    fecha_desde: date | None = Query(None, alias="fechaDesde"),
    fecha_hasta: date | None = Query(None, alias="fechaHasta"),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_sucursal_empresa(db, empresa_id, sucursal_id)
    _assert_role_domiciliario(auth)
    domiciliario_id = _assert_auth_domiciliario(db, auth)
    start, end = _fecha_rango(fecha, fecha_desde, fecha_hasta)
    return _domicilio_contadores(db, empresa_id, sucursal_id, domiciliario_id, start, end)


@router.get("/metricas", response_model=DomicilioMetricasResponse)
def obtener_metricas_domicilios(
    empresa_id: int = Query(..., alias="empresaID"),
    sucursal_id: int | None = Query(None, alias="sucursalID"),
    fecha_desde: date | None = Query(None, alias="fechaDesde"),
    fecha_hasta: date | None = Query(None, alias="fechaHasta"),
    anio: int | None = Query(None, alias="anio"),
    mes: int | None = Query(None, ge=1, le=12),
    dia: int | None = Query(None, ge=1, le=31),
    domiciliario_id: int | None = Query(None, alias="domiciliarioID"),
    agrupar_por: str = Query("mes", alias="agruparPor"),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_sucursal_empresa(db, empresa_id, sucursal_id)

    allowed_group_by = {
        "anio",
        "mes",
        "dia",
        "domiciliario",
        "estadoEntrega",
        "estadoPedido",
        "novedad",
        "barrio",
        "zona",
    }
    if agrupar_por not in allowed_group_by:
        raise _err(
            "DOMICILIO_METRICAS_GROUP_INVALID",
            "agruparPor debe ser anio, mes, dia, domiciliario, estadoEntrega, estadoPedido, novedad, barrio o zona",
            status_code=400,
        )

    if fecha_desde is None or fecha_hasta is None:
        today = colombia_today()
        target_year = int(anio or today.year)
        if mes is not None and dia is not None:
            fecha_desde = date(target_year, int(mes), int(dia))
            fecha_hasta = fecha_desde
        elif mes is not None:
            fecha_desde = date(target_year, int(mes), 1)
            next_month = date(target_year + (1 if int(mes) == 12 else 0), 1 if int(mes) == 12 else int(mes) + 1, 1)
            fecha_hasta = next_month - timedelta(days=1)
        else:
            fecha_desde = date(target_year, 1, 1)
            fecha_hasta = date(target_year, 12, 31)

    if fecha_hasta < fecha_desde:
        raise _err("DOMICILIO_METRICAS_RANGE_INVALID", "fechaHasta no puede ser menor que fechaDesde", status_code=400)

    params = _metricas_base_params(
        empresa_id=int(empresa_id),
        sucursal_id=sucursal_id,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
        domiciliario_id=domiciliario_id,
        estado_para_entrega=produccion_service.estado_produccion_id(db, produccion_service.ESTADO_PARA_ENTREGA),
    )
    return DomicilioMetricasResponse(
        empresaID=int(empresa_id),
        sucursalID=(int(sucursal_id) if sucursal_id is not None else None),
        fechaDesde=fecha_desde,
        fechaHasta=fecha_hasta,
        agruparPor=agrupar_por,
        resumen=_metricas_resumen(db, params),
        items=_metricas_rows(db, params, agrupar_por),
        porDomiciliario=_metricas_rows(db, params, "domiciliario"),
        porEstadoEntrega=_metricas_rows(db, params, "estadoEntrega"),
        porEstadoPedido=_metricas_rows(db, params, "estadoPedido"),
        porBarrio=_metricas_rows(db, params, "barrio"),
        porZona=_metricas_rows(db, params, "zona"),
        novedades=[
            item
            for item in _metricas_rows(db, params, "novedad")
            if item.novedad
        ],
        detalleNovedades=_metricas_novedades_detalle(db, params),
    )


@router.post("/pedidos/{pedido_id}/asignar", response_model=PedidoAsignadoResponse)
def autoasignar_pedido(
    pedido_id: int,
    empresa_id: int = Query(..., alias="empresaID"),
    sucursal_id: int | None = Query(None, alias="sucursalID"),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_sucursal_empresa(db, empresa_id, sucursal_id)
    _assert_role_domiciliario(auth)
    domiciliario_id = _assert_auth_domiciliario(db, auth)

    pedido = (
        db.query(Pedido)
        .filter(Pedido.idPedido == int(pedido_id), Pedido.empresaID == int(empresa_id))
        .first()
    )
    if not pedido:
        raise _err("PEDIDO_NOT_FOUND", "Pedido no encontrado", status_code=404)
    if sucursal_id is not None and int(pedido.sucursalID) != int(sucursal_id):
        raise _err("DOMICILIO_SCOPE_INVALID", "Pedido no pertenece a la sucursal indicada", status_code=403)

    entrega = (
        db.query(Entrega)
        .filter(Entrega.pedidoID == int(pedido_id), Entrega.empresaID == int(empresa_id))
        .order_by(Entrega.intentoNumero.desc(), Entrega.idEntrega.desc())
        .with_for_update()
        .first()
    )
    if not entrega:
        raise _err("DOMICILIO_NOT_FOUND", "Entrega no encontrada para el pedido", status_code=404)

    if domicilio_service.is_store_pickup_tipo_entrega(entrega.tipoEntrega):
        raise _err(
            "DOMICILIO_STORE_PICKUP_TAKE_NOT_ALLOWED",
            "Los pedidos para recoger en tienda no permiten asignar domiciliario",
            status_code=400,
        )

    estado_anterior = domicilio_service.estado_norm(entrega.estadoEntregaID)
    estado_pendiente_id = domicilio_service.resolve_estado_entrega_id(db, ESTADO_PENDIENTE)
    if entrega.domiciliarioID is not None or int(entrega.estadoEntregaID) != int(estado_pendiente_id):
        raise _err(
            "DOMICILIO_ALREADY_ASSIGNED",
            "El pedido ya fue asignado a otro domiciliario.",
            status_code=409,
        )

    domicilio_service.assert_domiciliario_capacity(
        db=db,
        empresa_id=int(empresa_id),
        sucursal_id=(int(entrega.sucursalID) if entrega.sucursalID is not None else None),
        domiciliario_id=domiciliario_id,
    )
    domicilio_service.assert_transition_allowed_for_empresa(
        db=db,
        empresa_id=int(entrega.empresaID),
        current=estado_anterior,
        target=ESTADO_ASIGNADO,
    )

    assigned_at = colombia_now_naive()
    estado_asignado_id = domicilio_service.resolve_estado_entrega_id(db, ESTADO_ASIGNADO)
    updated_rows = (
        db.query(Entrega)
        .filter(
            Entrega.idEntrega == int(entrega.idEntrega),
            Entrega.empresaID == int(empresa_id),
            Entrega.pedidoID == int(pedido_id),
            Entrega.domiciliarioID == None,
            Entrega.estadoEntregaID == estado_pendiente_id,
        )
        .update(
            {
                Entrega.domiciliarioID: int(domiciliario_id),
                Entrega.fechaAsignacion: assigned_at,
                Entrega.updatedAt: assigned_at,
                Entrega.estadoEntregaID: estado_asignado_id,
            },
            synchronize_session=False,
        )
    )
    if updated_rows != 1:
        db.rollback()
        raise _err(
            "DOMICILIO_ALREADY_ASSIGNED",
            "El pedido ya fue asignado a otro domiciliario.",
            status_code=409,
        )

    entrega.domiciliarioID = int(domiciliario_id)
    entrega.fechaAsignacion = assigned_at
    entrega.updatedAt = assigned_at
    entrega.estadoEntregaID = estado_asignado_id
    _audit_domicilio_action(
        db=db,
        auth=auth,
        entrega=entrega,
        accion="AUTOASIGNACION",
        estado_anterior=estado_anterior,
        estado_nuevo=ESTADO_ASIGNADO,
        extra={"pedidoID": int(pedido_id), "usuarioTomadorID": int(auth.userID)},
    )
    whatsapp_service.encolar_notificacion_nuevo_pedido_domiciliario(
        db,
        empresa_id=int(entrega.empresaID),
        pedido_id=int(pedido.idPedido),
        entrega_id=int(entrega.idEntrega),
        domiciliario_id=int(domiciliario_id),
    )
    db.commit()

    cliente = (
        db.query(Cliente)
        .filter(Cliente.idCliente == int(pedido.clienteID), Cliente.empresaID == int(empresa_id))
        .first()
    )
    produccion = (
        db.query(Produccion)
        .filter(
            Produccion.idProduccion == entrega.produccionID,
            Produccion.empresaID == int(empresa_id),
        )
        .first()
    )
    start, end = _fecha_rango(colombia_today(), None, None)
    detalle_id_to_pedido_id = {}
    if produccion and getattr(produccion, "pedidoDetalleID", None) is not None:
        detalle_id_to_pedido_id[int(produccion.pedidoDetalleID)] = int(pedido.idPedido)
    try:
        product_payload = _pedido_product_payload_map(
            db,
            empresa_id,
            [int(pedido.idPedido)],
            detalle_id_to_pedido_id=detalle_id_to_pedido_id,
        ).get(int(pedido.idPedido), {})
    except SQLAlchemyError:
        domicilios_logger.error("No fue posible enriquecer pedido asignado con productos. pedido_id=%s", pedido.idPedido, exc_info=True)
        product_payload = {}
    base_item = _build_pedido_disponible_item(
        entrega,
        pedido,
        cliente,
        produccion,
        arreglo=product_payload.get("arreglo"),
        productos=product_payload.get("productos") or [],
        image_url=product_payload.get("imageUrl"),
    )
    return PedidoAsignadoResponse(
        **base_item.model_dump(),
        idEntrega=int(entrega.idEntrega),
        domiciliarioID=int(domiciliario_id),
        fechaAsignacion=assigned_at,
        contadores=_domicilio_contadores(db, empresa_id, sucursal_id, domiciliario_id, start, end),
    )


@router.get("/mis-entregas/propias", response_model=DomicilioCourierListResponse)
def listar_mis_entregas_propias(
    empresa_id: int = Query(..., alias="empresaID"),
    sucursal_id: int | None = Query(None, alias="sucursalID"),
    fecha: date = Query(default_factory=colombia_today),
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    assert_same_empresa(auth, empresa_id)
    _assert_sucursal_empresa(db, empresa_id, sucursal_id)
    domiciliario_id = _assert_auth_domiciliario(db, auth)

    rows = _build_mis_entregas_query(db, empresa_id, sucursal_id, domiciliario_id, fecha).all()
    items = _build_courier_cards_with_images(db, empresa_id, rows)
    items = sort_operativo(
        items,
        due_at=lambda item: item.fechaEntregaProgramada,
        priority=lambda item: item.prioridad,
    )
    return DomicilioCourierListResponse(items=items, total=len(items))


@router.get(
    "/{entrega_id}",
    response_model=DomicilioDetailResponse,
    responses={
        200: {"description": "Detalles del pedido con items e imágenes"},
        401: {"description": "No autorizado"},
        403: {"description": "Sin permisos"},
        404: {"description": "Entrega no encontrada"},
    }
)
def obtener_detalle_domicilio(
    entrega_id: int,
    db: Session = Depends(get_db),
    auth=Depends(get_current_auth_context),
):
    """
    GET /domicilios/:id - Devuelve detalles del pedido con items e imágenes.
    
    Requisitos:
    - Autenticación: Bearer token con acceso al módulo domicilios
    - Respuesta: JSON con items: [{ productId, name, qty, imageUrl }]
    - No devolver mensaje del cliente en listados; como customerMessage solo a usuarios autorizados
    - Errores: 200 / 401 / 403 / 404
    """
    try:
        # Obtener la entrega con validaciones de empresa
        entrega = (
            db.query(Entrega)
            .filter(
                Entrega.idEntrega == int(entrega_id),
                Entrega.empresaID == int(auth.empresaID),
            )
            .first()
        )
        
        if not entrega:
            raise HTTPException(
                status_code=404,
                detail={"code": "DOMICILIO_NOT_FOUND", "message": "Entrega no encontrada"},
            )
        
        assert_same_empresa(auth, int(entrega.empresaID))
        _assert_entrega_actor_scope(entrega, auth, db)
        
        # Obtener el pedido asociado
        pedido = (
            db.query(Pedido)
            .filter(
                Pedido.idPedido == int(entrega.pedidoID),
                Pedido.empresaID == int(entrega.empresaID),
            )
            .first()
        )
        
        if not pedido:
            raise HTTPException(
                status_code=404,
                detail={"code": "PEDIDO_NOT_FOUND", "message": "Pedido no encontrado"},
            )
        
        # Obtener cliente
        cliente = (
            db.query(Cliente)
            .filter(
                Cliente.idCliente == int(pedido.clienteID),
                Cliente.empresaID == int(pedido.empresaID),
            )
            .first()
        )
        cliente_nombre = str((cliente.nombreCompleto if cliente else None) or "Cliente")
        
        # Obtener detalles del pedido con JOIN a productos
        detalles = (
            db.query(PedidoDetalle, Producto)
            .outerjoin(
                Producto,
                (Producto.idProducto == PedidoDetalle.productoID)
                & (Producto.empresaID == PedidoDetalle.empresaID),
            )
            .filter(
                PedidoDetalle.pedidoID == int(pedido.idPedido),
                PedidoDetalle.empresaID == int(pedido.empresaID),
            )
            .order_by(PedidoDetalle.idPedidoDetalle.asc())
            .all()
        )
        
        # Construir lista de items
        items: list[OrderItemDetail] = []
        for detalle, producto in detalles:
            items.append(
                OrderItemDetail(
                    productId=int((producto.idProducto if producto else detalle.productoID) or 0),
                    name=str((producto.nombreProducto if producto else None) or "Producto"),
                    qty=int(detalle.cantidad or 0),
                    imageUrl=(
                        str(getattr(producto, "imageUrl", None))
                        if producto and getattr(producto, "imageUrl", None)
                        else None
                    ),
                )
            )
        
        # Construir respuesta con formato correcto
        numero_pedido_base = str(pedido.numeroPedido or pedido.idPedido)
        numero_pedido_str = (
            numero_pedido_base
            if int(pedido.empresaID) == 3
            else str(pedido.codigoPedido or numero_pedido_base)
        )
        auditoria = _domicilio_auditoria(db, entrega)
        novedad_summary = _novedad_audit_summary(auditoria, entrega)
        
        return DomicilioDetailResponse(
            idEntrega=int(entrega.idEntrega),
            numeroPedido=numero_pedido_str,
            cliente=cliente_nombre,
            estado=domicilio_service.estado_norm(entrega.estadoEntregaID),
            items=items,
            customerMessage=(str(entrega.mensaje or "") or None),
            auditoria=auditoria,
            **novedad_summary,
        )
        
    except HTTPException:
        raise
    except Exception as e:
        domicilios_logger.error("Error obteniendo detalle de domicilio %s", entrega_id, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail={"code": "INTERNAL_ERROR", "message": "Error interno del servidor"},
        ) from e
