# Aprobaciones humanas verificables

Las tareas sensibles ya no dependen únicamente de `--human-approved` para
cruzar la frontera de adaptadores. Una simulación que requiere aprobación debe
presentar un registro local firmado con HMAC-SHA-256 y una clave de al menos 256
bits.

El registro autoriza un contrato exacto:

- identificador y SHA-256 de la tarea;
- rama, proveedor, modo y versiones de política y catálogo;
- capacidades solicitadas y permiso para usar proveedores remotos;
- riesgo, alcance, profundidad y criticidad;
- escritura externa, acción destructiva y acceso a secretos;
- estimaciones de tokens de entrada, salida y costo;
- referencia sanitizada del aprobador, emisión y caducidad.

Si cambia cualquiera de estos datos, la aprobación deja de ser válida. Un alto
duro de la política continúa siendo imposible de aprobar.

## 1. Crear la clave local

```bash
python -m ai_workspace.cli approvals keygen
```

La clave se crea por defecto en `.ai-workspace/approval.key`, no se imprime y no
se sobrescribe. `.ai-workspace/` está excluido de Git. La clave es un secreto:
limita su acceso con los controles del sistema operativo y no la copies al
repositorio, a un issue o a un pull request.

## 2. Emitir una aprobación

Primero calcula el SHA-256 exacto del archivo de tarea. Después emite un registro
con el mismo contrato que utilizará la simulación:

```bash
python -m ai_workspace.cli approvals issue \
  --output .ai-workspace/approval-tarea-001.json \
  --approver-reference owner-001 \
  --task-id tarea-001 \
  --task-sha256 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --branch feature/mi-cambio \
  --provider chatgpt \
  --mode quality \
  --risk high --scope large --depth advanced \
  --estimated-input-tokens 1000 \
  --estimated-output-tokens 250 \
  --estimated-cost-usd 1.25
```

Usa también `--critical`, `--external-write`, `--destructive-action` o
`--secret-access` cuando formen parte de la tarea. La vigencia permitida es de 1
a 1,440 minutos. El archivo de salida no puede existir previamente.

## 3. Verificar antes de usar

`approvals verify` recibe el archivo y repite todos los argumentos del contrato.
Comprueba la firma, la vigencia y la coincidencia exacta. Devuelve código `2` si
la clave, la tarea, la rama, el proveedor, la clasificación, los permisos o el
presupuesto no coinciden.

## 4. Preparar una simulación sensible

```bash
python -m ai_workspace.cli dry-run \
  --risk high --scope large --depth advanced \
  --branch feature/mi-cambio \
  --estimated-input-tokens 1000 \
  --estimated-output-tokens 250 \
  --estimated-cost-usd 1.25 \
  --task-id tarea-001 \
  --prompt-file .ai-workspace/tarea-001.txt \
  --approval-file .ai-workspace/approval-tarea-001.json
```

El comando calcula la huella del archivo, selecciona el proveedor y reconstruye
el contrato esperado. Sólo después de verificarlo vuelve a evaluar la política
como aprobada. `--human-approved` permanece disponible para evaluar y planificar,
pero no sustituye el registro firmado en una simulación sensible.

## Modelo de seguridad

HMAC demuestra que el registro fue emitido por alguien que posee la clave local;
no crea una identidad pública ni sustituye los permisos del sistema operativo.
Quien obtenga la clave podrá emitir aprobaciones, por lo que debe rotarse si se
sospecha una copia. Los archivos no contienen prompts, respuestas ni la clave.
