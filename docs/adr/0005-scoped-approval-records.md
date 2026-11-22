# ADR 0005: Aprobaciones firmadas y limitadas a un contrato exacto

- Estado: aceptada
- Fecha: 2026-11-22

## Contexto

La política ya indicaba cuándo pedir aprobación, pero una opción booleana no
demuestra vigencia ni evita reutilizar una aprobación después de cambiar la
tarea, el destino o el presupuesto. Las futuras integraciones reales necesitan
una evidencia verificable antes de provocar efectos externos.

## Decisión

Se adoptan registros JSON firmados con HMAC-SHA-256 y una clave local de 256 bits.
Cada registro cubre exactamente una tarea, rama, proveedor, versiones de política
y catálogo, capacidades, clasificación, conjunto de permisos y estimación de
presupuesto. Incluye emisión, caducidad y una referencia sanitizada del aprobador.

La simulación valida el registro antes de convertir la decisión pendiente en una
decisión aprobada. La aprobación nunca modifica un alto duro ni autoriza `main`.

## Consecuencias

- Una modificación del registro invalida la firma.
- Un cambio de tarea, identificador, rama, proveedor, riesgo, permisos, tokens o
  costo invalida el alcance.
- La clave no se imprime, no se versiona y debe protegerse localmente.
- HMAC es apropiado para un workspace personal, pero no ofrece firma pública ni
  separación entre múltiples organizaciones.
- Los registros tienen una vigencia máxima de 24 horas y no se sobrescriben.
- No se añaden dependencias externas.
