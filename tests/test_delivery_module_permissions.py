from types import SimpleNamespace
import pytest
from fastapi import HTTPException
from app.routers import domicilios, admin


def auth(role="Pedidos", active=True, allowed=True):
    return SimpleNamespace(rol=role, roles=[], esGlobalJoin=False,
        modulosActivosPlan={"domicilios"} if active else set(),
        can=lambda module, action: allowed and module == "domicilios" and action == "puedeVer")


@pytest.mark.parametrize("role", ["Pedidos", "Domiciliario", "Florista", "Admin"])
def test_module_access_allows_delivery_management(role):
    actor = auth(role)
    domicilios._assert_admin_can_manage_domiciliarios(actor)
    domicilios._assert_admin_can_correct_trazabilidad(actor)
    admin._assert_admin(actor)
    domicilios._assert_entrega_actor_scope(SimpleNamespace(domiciliarioID=99), actor, None)


@pytest.mark.parametrize("active,allowed", [(False, True), (True, False), (False, False)])
def test_without_module_access_management_is_denied(active, allowed):
    actor = auth(active=active, allowed=allowed)
    for guard in (domicilios._assert_admin_can_manage_domiciliarios, domicilios._assert_admin_can_correct_trazabilidad, admin._assert_admin):
        with pytest.raises(HTTPException) as exc:
            guard(actor)
        assert exc.value.status_code == 403


def test_every_route_dependency_accepts_view_access_and_rejects_missing_access():
    for router in (domicilios.router, admin.router):
        for route in router.routes:
            for dependency in route.dependencies:
                guard = dependency.dependency
                if guard.__qualname__.startswith("require_module_access."):
                    guard(auth())
                    with pytest.raises(HTTPException):
                        guard(auth(allowed=False))
