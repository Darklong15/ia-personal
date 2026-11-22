# Adaptadores de proveedores

Los adaptadores forman la frontera entre el planificador y las futuras
integraciones reales con ChatGPT, Gemini CLI y agentes locales. La implementación
actual sólo prepara una invocación sanitizada; nunca la ejecuta.

## Garantías actuales

- Rechaza planes bloqueados o pendientes de aprobación.
- Usa únicamente el proveedor principal autorizado por el plan.
- Impide proveedores remotos cuando el plan exige ejecución local.
- Valida el adaptador y el modo declarado por el proveedor.
- Sustituye el prompt por longitud y SHA-256 en la salida auditable.
- No inicia procesos, abre conexiones, usa credenciales ni transmite contenido.
- Exige una aprobación firmada y vigente cuando la política marca la tarea como
  sensible.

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

## Próxima etapa

Cada integración real deberá vivir detrás de su adaptador, volver a validar el
plan inmediatamente antes del efecto externo y registrar uso y costo reportado
en la [bitácora de ejecuciones](execution-audit.md).
Las conexiones remotas y los subprocesos requerirán autorización específica y
pruebas de integración independientes.
