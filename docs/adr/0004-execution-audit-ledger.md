# ADR 0004: Bitácora local encadenada para ejecuciones

- Estado: aceptada
- Fecha: 2026-11-22

## Contexto

La política define límites de tokens y costos, pero hasta ahora el workspace no
tenía una forma común de conservar el uso real reportado por ChatGPT, Gemini CLI
o agentes locales. Guardar respuestas completas o texto libre aumentaría el
riesgo de filtrar prompts, secretos o datos personales.

## Decisión

Se adopta una bitácora JSON Lines local, de sólo incorporación y con cadena
SHA-256. Cada evento usa un esquema cerrado de metadatos sanitizados. El costo se
serializa como decimal canónico. La verificación debe aprobar antes de añadir un
registro o calcular un resumen.

La bitácora vive de forma predeterminada dentro de `.ai-workspace/`, fuera del
control de versiones. El núcleo no ejecuta proveedores ni escribe automáticamente:
el operador o un adaptador futuro registra el resultado de manera explícita.

## Consecuencias

- Se pueden medir tokens, caché, costo, rondas y uso por proveedor y modo.
- Una alteración parcial o reordenamiento rompe la cadena y bloquea nuevos datos.
- Los prompts y respuestas quedan fuera del esquema por construcción.
- La cadena no protege contra sustitución total del archivo por un actor con
  acceso al disco; será posible anclar su hash principal en una etapa posterior.
- La primera versión supone un único escritor y no añade dependencias externas.
