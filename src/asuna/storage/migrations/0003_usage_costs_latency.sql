-- Telemetria de latencia por llamada al proveedor LLM (decision del usuario del
-- 2026-07-20: registrar tokens, modelo y latencia del proveedor local con
-- costo 0 MXN). La columna aplica a todos los proveedores. NULL significa
-- latencia desconocida (p. ej. uso rescatado de una respuesta invalida).
-- La no-negatividad la valida la capa tipada (UsageCostRow).

ALTER TABLE usage_costs ADD COLUMN latency_ms INTEGER;
