# Adaptadores de proveedores

Los adaptadores forman la frontera entre el planificador y las integraciones con
ChatGPT, Gemini CLI y agentes locales. ChatGPT sólo prepara invocaciones
sanitizadas. Los adaptadores `local` y `gemini-cli` pueden cruzar fronteras de
proceso controladas y auditadas.

## Garantías actuales

- Rechaza planes bloqueados o pendientes de aprobación.
- Usa únicamente el proveedor principal autorizado por el plan.
- Impide proveedores remotos cuando el plan exige ejecución local.
- Valida el adaptador y el modo declarado por el proveedor.
- Sustituye el prompt por longitud y SHA-256 en la salida auditable.
- No inicia procesos, abre conexiones, usa credenciales ni transmite contenido.
- Exige una aprobación firmada y vigente cuando la política marca la tarea como
  sensible.

Las garantías anteriores corresponden a `dry-run`. `local-run` añade un proceso
permitido sin red. `gemini-run` añade una llamada remota por una instalación de
Gemini CLI validada, manteniendo `shell=False`, entrada por `stdin`, entorno
permitido explícitamente y límites. Consulta [la guía de ejecución local](local-execution.md)
y [la guía de Gemini CLI](gemini-cli-execution.md).

Consulta [aprobaciones humanas verificables](approval-records.md) para crear el
registro limitado a la tarea, ruta, permisos y presupuesto exactos.

## Simulación desde la CLI

El prompt se lee desde un archivo local para evitar incluirlo directamente en el
historial de comandos. El límite inicial es 1 MB.

```bash
python -m ai_workspace.cli dry-run \
  --risk low --scope small --depth basic \
  --branch feature/mi-cambio \
  --capability private-context --local-only \
  --task-id ejemplo-001 \
  --prompt-file .ai-workspace/prompt-local.txt
```

La respuesta incluye `executed: false`, el plan completo y los metadatos de la
invocación. El texto del prompt no aparece en JSON.

`.ai-workspace/` está excluido de Git para evitar que prompts o estado local se
incorporen por accidente al repositorio.

## Estado de integraciones

Gemini CLI ya vuelve a validar el plan antes del efecto remoto y registra uso
reportado o estimado en la [bitácora de ejecuciones](execution-audit.md). La
integración real de ChatGPT permanece deshabilitada y deberá incorporarse en otro
PR con autorización y pruebas independientes.
