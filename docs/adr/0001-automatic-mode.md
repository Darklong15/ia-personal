# ADR-0001: clasificación automática separada de autorización

- Estado: aceptada
- Fecha: 2026-11-21
- Rama de integración: `develob`

## Contexto

El workspace coordinará proveedores con costos y capacidades diferentes. Una
heurística opaca dentro de cada agente haría difícil explicar decisiones,
controlar gasto o impedir operaciones sensibles.

## Decisión

Usar un motor local, determinista y sin dependencias que lea una política TOML
versionada. El motor calcula un puntaje por riesgo, alcance y profundidad; la
criticidad explícita fuerza `quality`. Después, una fase independiente aplica
presupuesto, rama permitida y requisitos de aprobación.

Los tres modos son `fast`, `balanced` y `quality`. Esos nombres describen el
nivel de recursos, no un proveedor específico. ChatGPT, Gemini CLI y agentes
locales consumen la misma decisión y reportan uso con el mismo esquema.

## Consecuencias

- La misma entrada siempre produce la misma decisión y puede probarse sin red.
- Una clasificación de alta calidad no evade controles de seguridad.
- Los límites se pueden revisar sin cambiar código.
- El orquestador futuro deberá verificar el código de salida y registrar la
  aprobación; ignorarlo sería una violación del contrato.
- Los precios de modelos no se codifican aquí porque cambian; se usa costo real
  reportado por el proveedor y topes estables del workspace.

## Alternativas descartadas

- Dejar la decisión al modelo: menos auditable y susceptible a instrucciones no
  confiables.
- Elegir modo sólo por tokens: no representa riesgo, criticidad ni efectos
  externos.
- Permitir que una aprobación quite cualquier bloqueo: debilita la protección de
  `main` y el límite mensual duro.
