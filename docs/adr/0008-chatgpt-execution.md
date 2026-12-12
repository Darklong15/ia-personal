# ADR 0008: Ejecución remota mediante OpenAI Responses API

- Estado: aceptado
- Fecha: 2026-12-12

## Contexto

El registro ya describía ChatGPT, pero su adaptador sólo producía metadatos de
`dry-run`. El siguiente flujo necesita una conexión HTTP real sin debilitar la
política de ramas, aprobaciones, privacidad, presupuesto ni auditoría.

## Decisión

Incorporar `ChatGptExecutionBoundary` detrás del adaptador `chatgpt` y exponerlo
como `chatgpt-run`. La frontera usa `POST /v1/responses` sobre HTTPS mediante la
biblioteca estándar de Python, con credencial Bearer obtenida de una variable de
entorno y nunca persistida.

La frontera rechaza `main`, divergencias de rama, `private-context`,
`--local-only` y `allow_remote=false`. Revalida el plan, el adaptador y la
aprobación HMAC-SHA-256 inmediatamente antes de cada intento de red. Aplica
límites de entrada, salida y tiempo total, cancelación, reintentos acotados con
espera progresiva y diferenciación entre fallos temporales y definitivos.

La respuesta y los errores son transitorios. La bitácora v2 guarda únicamente
metadatos, hashes, tamaños, duración, estado sanitizado y métricas. El origen de
tokens y costo queda marcado como `provider-reported` o `estimated`.

## Consecuencias

- ChatGPT se convierte en la segunda integración remota real.
- No se añade ninguna dependencia externa ni se habilita el orquestador.
- El endpoint es configurable, pero debe ser HTTPS, compatible con Responses y
  pertenecer a una lista explícita de hosts revisables.
- Los reintentos respetan número de intentos, espera máxima, cancelación y plazo
  total; los errores de cuota o gasto no se tratan como temporales.
- CI prueba el contrato con un transporte falso, sin red ni credenciales.
