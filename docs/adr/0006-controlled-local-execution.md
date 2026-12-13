# ADR 0006: Ejecución local mediante procesos permitidos

- Estado: aceptada
- Fecha: 2026-11-24

## Contexto

El workspace podía clasificar, planificar y simular invocaciones, pero todavía no
existía un efecto operativo. Ejecutar texto como comando, heredar el entorno o
aceptar argumentos libres permitiría inyección, exposición de secretos y procesos
sin límites.

## Decisión

La primera ejecución real se limita al proveedor `local` y a un catálogo de
ejecutables con argumentos fijos. El prompt viaja por `stdin`; el proceso usa
`shell=False`, un entorno mínimo y un directorio privado. La frontera revalida la
rama, el plan y la aprobación inmediatamente antes de iniciar.

Se añaden timeout, cancelación, límites combinados de salida y eventos de auditoría
con métricas sanitizadas. Un trabajador determinista permite comprobar el circuito
sin conectar modelos externos.

## Consecuencias

- El workspace ya puede iniciar y controlar un proceso local autorizado.
- No se habilitan ChatGPT, Gemini ni un modelo local arbitrario.
- Añadir otro ejecutable requiere modificar el catálogo mediante revisión.
- La salida privada permanece transitoria y no se imprime ni se registra completa.
- El esquema de auditoría sube a versión 2 y continúa aceptando registros versión 1.
- No se añaden dependencias de producción.
