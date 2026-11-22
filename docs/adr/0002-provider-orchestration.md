# ADR 0002: separar planificación y ejecución de proveedores

- Estado: aceptada
- Fecha: 2026-11-22

## Contexto

El workspace debe coordinar ChatGPT, Gemini CLI y agentes locales sin permitir
que la selección automática omita aprobaciones, límites o fronteras de datos.
Además, probar la política no debe requerir credenciales ni llamadas reales.

## Decisión

Se mantienen tres capas:

1. `AutomaticPolicy` clasifica la tarea y decide si puede ejecutarse.
2. `ProviderRegistry` describe capacidades y prioridades mediante TOML.
3. `ExecutionPlanner` produce una ruta principal y alternativas compatibles.

Ninguna de estas capas ejecuta adaptadores. La ejecución real se añadirá detrás
de interfaces específicas y deberá volver a comprobar el contrato del plan.

## Consecuencias

- Las pruebas son deterministas y no consumen servicios externos.
- El modo no concede permisos ni levanta altos de seguridad.
- Las tareas privadas pueden exigir `local-only`.
- Añadir un proveedor requiere configuración, validación y pruebas explícitas.
- Todavía no se realizan llamadas reales a ChatGPT, Gemini CLI ni modelos
  locales; ese trabajo queda deliberadamente fuera de esta decisión.
