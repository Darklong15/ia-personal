# ADR 0003: frontera de adaptadores antes de la ejecución real

- Estado: aceptada
- Fecha: 2026-11-22

## Contexto

El planificador ya puede elegir ChatGPT, Gemini CLI o un agente local, pero la
selección no debe equivaler a ejecutar. Una conexión o un subproceso introduce
efectos externos, credenciales, costos y riesgos de fuga de contenido.

## Decisión

Se crea una frontera común que recibe un plan autorizado y contenido efímero.
Por ahora sólo produce metadatos de simulación: proveedor, operación, modo,
transporte, longitud y hash del prompt. El contenido no se serializa.

Los tres adaptadores iniciales son descriptivos:

- ChatGPT: `https-api` / `responses.create`.
- Gemini CLI: `subprocess` / `gemini`.
- Local: `local-runtime` / `generate`.

## Consecuencias

- Es posible probar el flujo completo sin cuentas ni consumo externo.
- Un plan bloqueado no puede llegar a un adaptador.
- Las bitácoras pueden identificar el contenido mediante hash sin almacenarlo.
- Todavía no existe ejecución real; cada transporte se implementará y revisará
  por separado.
