# Bitácora de ejecuciones

La bitácora conserva evidencia local y sanitizada de las decisiones y del uso de
recursos. Su formato es JSON Lines y cada registro incluye el hash del registro
anterior, por lo que una modificación, eliminación o reordenamiento posterior se
detecta durante la verificación.

El esquema versión 2 añade métricas sanitizadas de procesos locales y conserva la
lectura de registros versión 1.

Gemini CLI añade los códigos `provider_usage_reported` o `usage_estimated` para
distinguir tokens medidos por el proveedor de las estimaciones previas. El costo
permanece identificado como estimado porque Gemini CLI no lo reporta directamente.
ChatGPT aplica la misma distinción y añade `provider_cost_reported` únicamente
cuando el endpoint lo entrega; de lo contrario registra `cost_estimated`.
El backend `local_llm` distingue igualmente `provider_usage_reported` de
`usage_estimated` y registra siempre `local_zero_cost` con costo USD `0`.

## Datos registrados

- identificador y huella SHA-256 de la tarea;
- versión de política, proveedor, modo y estado;
- estado y referencia sanitizada de la aprobación;
- tokens de entrada, salida y lectura de caché;
- costo en USD como decimal, rondas y agentes;
- códigos de motivo y hash opcional del resumen;
- fecha UTC, secuencia y cadena de hashes.
- duración, código de salida o estado HTTP sanitizado, tamaños, hashes y señales
  de timeout o cancelación.

No existen campos para prompts, respuestas, secretos ni notas de texto libre.
Los identificadores y códigos aceptan únicamente caracteres acotados. El archivo
predeterminado es `.ai-workspace/audit.jsonl`, una ruta local excluida de Git.

## Registrar un evento

Calcula las huellas fuera de la bitácora y registra sólo los hashes:

```bash
python -m ai_workspace.cli audit record \
  --task-id tarea-001 \
  --task-sha256 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --provider local \
  --mode quality \
  --status succeeded \
  --approval-status approved \
  --approval-reference approval-001 \
  --input-tokens 1200 \
  --output-tokens 300 \
  --cache-read-tokens 200 \
  --cost-usd 0.45 \
  --rounds 2 \
  --reason-code human_approval_recorded
```

Una ejecución `prepared` o `succeeded` no puede declararse con una aprobación
pendiente, denegada o caducada. Una aprobación confirmada requiere una referencia
sanitizada para vincular la evidencia sin guardar identidad o conversación libre.

## Verificar integridad

```bash
python -m ai_workspace.cli audit verify
```

La verificación comprueba esquema, secuencia, valores canónicos, hash de cada
registro y enlace con el registro anterior. Si la cadena no es válida, se impiden
nuevas incorporaciones y los resúmenes.

## Resumir uso mensual

```bash
python -m ai_workspace.cli audit summary --month 2026-11
```

El resultado agrega tokens, lecturas de caché, costo, rondas y conteos por
proveedor, modo y estado. El costo se conserva como decimal para evitar errores
de redondeo binario.

## Límites de la primera versión

La cadena es una evidencia de alteraciones, no evita que alguien con acceso al
disco sustituya el archivo completo. El diseño actual asume un solo escritor. Una
integración futura puede anclar periódicamente el hash principal en un almacén
protegido y añadir bloqueo de concurrencia sin cambiar los registros existentes.
