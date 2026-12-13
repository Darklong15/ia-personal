# Ejecución segura con Gemini CLI

El comando `gemini-run` habilita la primera integración remota real del
workspace. ChatGPT continúa limitado a planificación y `dry-run`.

La implementación sigue el modo headless oficial de Gemini CLI: el prompt se
envía por `stdin` y la respuesta se solicita con `--output-format json`. La
referencia oficial está en
[Headless mode](https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/headless.md).

## Autorización

Antes de invocar Gemini, la frontera:

1. rechaza la rama `main` y comprueba la coincidencia de rama;
2. fuerza el proveedor `gemini_cli` mediante el planificador común;
3. rechaza `--local-only`, `allow_remote=false` y `private-context`;
4. verifica una aprobación HMAC-SHA-256 cuando la política la requiere;
5. vuelve a planificar inmediatamente antes de cruzar el adaptador;
6. comprueba que el proveedor sea remoto, requiera red y use `gemini-cli`;
7. registra el inicio antes de enviar contenido.

`--human-approved` nunca sustituye el registro firmado en `gemini-run`.

## Ejecutable y versión

No se usa `PATH`, `where`, `which` ni una búsqueda recursiva para localizar el
programa. El resolutor acepta:

- `--gemini-executable` con una ruta absoluta cuyo nombre sea `gemini`,
  `gemini.exe` o `gemini.cmd`;
- rutas absolutas declaradas en `config/gemini_cli.toml`;
- un conjunto pequeño de ubicaciones de instalación conocidas por plataforma.

Antes de cada solicitud se ejecuta `--version` con límites propios. La versión
mínima configurada es `0.68.0`; una salida inválida, una versión anterior o la
ausencia del ejecutable bloquean el envío.

## Frontera del proceso

- La lista de argumentos es fija: JSON, modo de aprobación `plan` y confianza
  sólo para el directorio privado controlado.
- Se usa `subprocess.Popen` con `shell=False`.
- El prompt viaja exclusivamente por `stdin` y nunca forma parte de argumentos.
- El `cwd` permanece en `.ai-workspace/gemini-runtime`.
- El proceso recibe un entorno mínimo y sólo variables de autenticación de
  Gemini/Google permitidas explícitamente.
- Se aplican límites de entrada, salida combinada, tiempo y cancelación.
- Los errores del proveedor se convierten en códigos canónicos.

El modo `plan` evita aprobaciones automáticas de herramientas. El directorio
privado controlado impide que Gemini herede el repositorio como contexto de
trabajo.

## Uso

```bash
python -m ai_workspace.cli gemini-run \
  --risk medium --scope medium --depth standard \
  --branch feature/gemini-cli-execution \
  --estimated-input-tokens 4000 \
  --estimated-output-tokens 1000 \
  --estimated-cost-usd 1.00 \
  --task-id gemini-example-001 \
  --prompt-file .ai-workspace/gemini-example-001.txt
```

Las tareas que requieren aprobación deben presentar `--approval-file` y una
clave válida. El alcance debe coincidir con proveedor `gemini_cli`,
`allow_remote=true`, capacidades, rama, clasificación y presupuesto exactos.

## Respuestas y medición

La respuesta privada sólo existe de manera transitoria en el resultado de
biblioteca. La salida JSON de la CLI no la imprime. La bitácora v2 conserva:

- estado, duración y código de salida;
- bytes y SHA-256 de salida y error;
- timeout, cancelación y límite de salida;
- tokens de entrada, salida y caché;
- origen de tokens: `provider-reported` o `estimated`;
- costo estimado, identificado por separado.

Si el JSON del proveedor no incluye estadísticas, se usan las estimaciones del
plan. No se guardan prompts, respuestas ni mensajes privados de error.

## Pruebas sin red

La suite usa `tests/fake_gemini_cli.py` como proceso real. El fake implementa
versión, JSON, métricas, fallos y límites sin credenciales ni conexiones de red.
