# ADR 0007: Ejecución remota mediante Gemini CLI

- Estado: aceptado
- Fecha: 2026-11-24

## Contexto

El registro ya describía Gemini CLI, pero su adaptador sólo preparaba metadatos.
El siguiente flujo operativo necesita enviar tareas reales sin exponer prompts en
argumentos, debilitar aprobaciones ni depender de credenciales en CI.

## Decisión

Incorporar una frontera `GeminiCliExecutionBoundary` que reutiliza planificación,
adaptadores, aprobaciones HMAC, auditoría v2 y el corredor acotado de procesos.

La frontera fuerza `gemini_cli`, exige autorización remota, rechaza contexto
privado, resuelve únicamente rutas absolutas permitidas y valida una versión
mínima. Gemini recibe el prompt por `stdin`, devuelve JSON y opera con
`shell=False`, `cwd` privado, entorno mínimo, timeout, cancelación y límites.

La respuesta es transitoria. La bitácora guarda sólo hashes, tamaños, códigos y
métricas. Los tokens reportados se distinguen de estimaciones; el costo permanece
estimado.

## Consecuencias

- Gemini CLI se convierte en la primera integración remota real.
- ChatGPT permanece sin conexión real.
- La autenticación inicial admite sólo variables específicas del proveedor.
- Las instalaciones fuera de ubicaciones conocidas deben declarar una ruta
  absoluta.
- CI prueba el contrato mediante un proceso falso, sin red ni credenciales.
