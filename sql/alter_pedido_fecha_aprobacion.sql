BEGIN;

ALTER TABLE petalops.pedido
  ADD COLUMN IF NOT EXISTS fecha_aprobacion TIMESTAMP WITHOUT TIME ZONE NULL;

COMMENT ON COLUMN petalops.pedido.fecha_aprobacion IS
  'Fecha del reconocimiento contable al aprobar el pedido. NULL conserva fecha_pedido para registros legados.';

CREATE INDEX IF NOT EXISTS idx_pedido_empresa_sucursal_fecha_contable
  ON petalops.pedido (
    empresa_id,
    sucursal_id,
    (COALESCE(fecha_aprobacion, fecha_pedido))
  );

COMMIT;
