# Ejecución local controlada

El ejecutor local completa el primer flujo operativo de extremo a extremo sin
conectarse a ChatGPT ni Gemini. Reutiliza el planificador, el adaptador `local`,
las aprobaciones HMAC y la bitácora encadenada.

## Flujo de autorización

Antes de iniciar un proceso, el ejecutor:

1. lee directamente la rama activa de `.git/HEAD`;
2. bloquea `main`, estados separados y ramas distintas a la tarea;
3. planifica con `allow_remote=false` y la capacidad `private-context`;
4. confirma que el proveedor y adaptador seleccionados sean `local`;
5. verifica una aprobación firmada cuando la política la requiere;
6. vuelve a evaluar el plan inmediatamente antes del efecto;
7. registra el evento de inicio en la bitácora.

`--human-approved` no sustituye el registro firmado en `local-run`.

## Frontera del proceso

- El programa se selecciona por nombre desde `config/local_execution.toml`.
- El ejecutable debe resolver a una ruta absoluta.
- Los argumentos son fijos y no aceptan `{prompt}` ni `{input}`.
- El contenido de la tarea se entrega exclusivamente por `stdin`.
- `subprocess.Popen` se usa con `shell=False`.
- El directorio de trabajo debe permanecer dentro de `.ai-workspace/`.
- El proceso no hereda `PATH`, credenciales ni el entorno general.
- Se aplican timeout, cancelación y límites de entrada y salida combinada.

La salida y el error estándar existen de forma transitoria para el llamador de la
biblioteca. La respuesta JSON de la CLI y la bitácora sólo contienen tamaños,
hashes, duración, estado y código de salida.

## Programa inicial

El catálogo incluye `builtin_worker`, un proceso local determinista que lee la
entrada, calcula su SHA-256 y devuelve metadatos sanitizados. Sirve para verificar
todo el circuito de proceso sin habilitar todavía un modelo ni una conexión
externa.

Un futuro programa local debe incorporarse a la lista explícita mediante otro PR.
No se aceptan comandos proporcionados por el prompt ni argumentos construidos por
concatenación.

## Ejecución de bajo riesgo

```bash
python -m ai_workspace.cli local-run \
  --risk low --scope small --depth basic \
  --branch feature/local-execution \
  --task-id local-001 \
  --prompt-file .ai-workspace/local-001.txt
```

La respuesta indica `succeeded`, el código de salida y las huellas de la salida,
pero no imprime el prompt ni la respuesta privada.

## Tareas que requieren aprobación

La aprobación debe usar exactamente:

- proveedor `local`;
- capacidad `private-context`;
- `--local-only`;
- la misma rama, clasificación, tarea, tokens y costo de `local-run`.

Después se proporciona con:

```bash
python -m ai_workspace.cli local-run \
  --risk high --scope large --depth advanced \
  --branch feature/local-execution \
  --estimated-input-tokens 1000 \
  --estimated-output-tokens 250 \
  --estimated-cost-usd 1.25 \
  --task-id local-quality-001 \
  --prompt-file .ai-workspace/local-quality-001.txt \
  --approval-file .ai-workspace/approval-local-quality-001.json
```

## Simulación determinista

`--simulate` recorre autorización, planificación y auditoría, pero no inicia el
programa. La salida depende únicamente del identificador, la huella, el tamaño y
el programa seleccionado.

## Auditoría

La versión 2 del esquema añade métricas de proceso compatibles con registros
anteriores:

- duración en milisegundos;
- código de salida;
- bytes de entrada, salida y error;
- hashes de salida y error capturados;
- timeout, cancelación, límite de salida y simulación.

Se escriben dos eventos: `prepared` antes del proceso y el resultado después. Un
fallo de la bitácora antes del inicio bloquea la ejecución.
