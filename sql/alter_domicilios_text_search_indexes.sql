-- Domicilios: proposed indexes. Review pg_indexes first; not applied automatically.
-- Execute outside a transaction (CREATE INDEX CONCURRENTLY).
-- pg_trgm installation requires the corresponding database privileges.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_domicilios_entrega_ultimo
ON petalops.entrega (empresa_id, pedido_id, intentonumero DESC NULLS LAST, id_entrega DESC);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_domicilios_entrega_texto
ON petalops.entrega USING gin ((translate(lower(coalesce(destinatario, '') || ' ' || coalesce(telefonodestino, '') || ' ' || coalesce(direccion, '') || ' ' || coalesce(barrionombre, '') || ' ' || coalesce(mensaje, '') || ' ' || coalesce(observaciongeneral, '') || ' ' || coalesce(observaciones, '') || ' ' || coalesce(motivonoentregado, '')), 'áàäâãåéèëêíìïîóòöôõúùüûñç̀́̂̃̈', 'aaaaaaeeeeiiiiooooouuuunc')) gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_domicilios_cliente_texto
ON petalops.cliente USING gin ((translate(lower(coalesce(nombre_completo, '') || ' ' || coalesce(telefono, '') || ' ' || coalesce(telefono_completo, '') || ' ' || coalesce(email, '')), 'áàäâãåéèëêíìïîóòöôõúùüûñç̀́̂̃̈', 'aaaaaaeeeeiiiiooooouuuunc')) gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_domicilios_pedido_texto
ON petalops.pedido USING gin ((translate(lower(coalesce(codigo_pedido, '')), 'áàäâãåéèëêíìïîóòöôõúùüûñç̀́̂̃̈', 'aaaaaaeeeeiiiiooooouuuunc')) gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_domicilios_producto_texto
ON petalops.producto USING gin ((translate(lower(coalesce(nombre_producto, '') || ' ' || coalesce(codigo_producto, '') || ' ' || coalesce(codigo_catalogo, '') || ' ' || coalesce(descripcion, '')), 'áàäâãåéèëêíìïîóòöôõúùüûñç̀́̂̃̈', 'aaaaaaeeeeiiiiooooouuuunc')) gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_domicilios_pedido_detalle_texto
ON petalops.pedido_detalle USING gin ((translate(lower(coalesce(observaciones_personalizados, '')), 'áàäâãåéèëêíìïîóòöôõúùüûñç̀́̂̃̈', 'aaaaaaeeeeiiiiooooouuuunc')) gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_domicilios_barrio_texto
ON petalops.barrio USING gin ((translate(lower(coalesce(nombre_barrio, '')), 'áàäâãåéèëêíìïîóòöôõúùüûñç̀́̂̃̈', 'aaaaaaeeeeiiiiooooouuuunc')) gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_domicilios_zona_texto
ON petalops.zona USING gin ((translate(lower(coalesce(nombre_zona, '')), 'áàäâãåéèëêíìïîóòöôõúùüûñç̀́̂̃̈', 'aaaaaaeeeeiiiiooooouuuunc')) gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_domicilios_empleado_texto
ON petalops.empleado USING gin ((translate(lower(coalesce(nombre_empleado, '') || ' ' || coalesce(telefono, '') || ' ' || coalesce(email, '') || ' ' || coalesce(usuario, '')), 'áàäâãåéèëêíìïîóòöôõúùüûñç̀́̂̃̈', 'aaaaaaeeeeiiiiooooouuuunc')) gin_trgm_ops);

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_domicilios_estado_entrega_texto
ON petalops.estado_entrega USING gin ((translate(lower(coalesce(codigo, '') || ' ' || coalesce(nombre, '')), 'áàäâãåéèëêíìïîóòöôõúùüûñç̀́̂̃̈', 'aaaaaaeeeeiiiiooooouuuunc')) gin_trgm_ops);

-- Refresh statistics after installation; compare EXPLAIN (ANALYZE, BUFFERS).
-- Short terms (<3 characters) may use tenant-scoped scans instead of trigram indexes.
-- Existing uq_pedido_empresa_sucursal_numero serves the exact-number path.
