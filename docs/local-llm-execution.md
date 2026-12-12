# Ejecución de LLM local

`local-llm-run` conecta el AI Workspace con una API de chat compatible con
OpenAI que se ejecuta en el mismo equipo. La integración sirve para Ollama, Jan
y servidores equivalentes, sin credenciales, dependencias Python adicionales ni
tráfico hacia proveedores remotos.

## Frontera de red

El adaptador acepta exclusivamente `127.0.0.1`, `localhost` o `::1`. Rechaza
usuarios, contraseñas, consultas y fragmentos en la URL, nunca sigue
redirecciones y crea la conexión HTTP directamente, sin leer proxies del
entorno. `localhost` se conecta como `127.0.0.1` para evitar resoluciones DNS o
archivos de hosts manipulados.

La ruta está fijada a `/v1/chat/completions`. El prompt viaja sólo en el cuerpo
JSON hacia loopback; nunca aparece en argumentos de procesos, salida de la CLI o
bitácora. No se envía cabecera `Authorization` ni se requiere una API key. Si un
servidor local exige autenticación, debe configurarse para uso local sin clave o
no podrá utilizarse con esta primera versión del adaptador.

## Configuración

El archivo [`config/local_llm.toml`](../config/local_llm.toml) define el host,
puerto, modelo y límites. La configuración predeterminada usa Ollama:

```toml
[local_llm]
version = "1.0"
host = "127.0.0.1"
port = 11434
model = "llama3.2"
request_timeout_ms = 60000
total_timeout_ms = 120000
max_input_bytes = 1000000
max_output_bytes = 2000000
max_output_tokens = 4096
max_retries = 2
initial_backoff_ms = 100
max_backoff_ms = 1000
```

Para Jan, cambia normalmente `port` a `1337` y `model` al identificador que
expone el servidor. En ambos casos conserva un host de loopback. No uses
`0.0.0.0`, direcciones LAN, nombres DNS ni URLs públicas.

## Uso

Guarda el prompt en `.ai-workspace/`, que está excluido de Git, y ejecuta:

```bash
python -m ai_workspace.cli local-llm-run \
  --risk low --scope small --depth basic \
  --branch feature/mi-cambio \
  --capability private-context --local-only \
  --task-id local-llm-001 \
  --prompt-file .ai-workspace/prompt-local.txt
```

El comando fuerza `allow_remote=false`, vuelve a comprobar rama y plan antes de
cada intento y rechaza `main` o una rama distinta a la declarada. Cuando la
política exige aprobación, debe proporcionarse un registro HMAC-SHA-256 firmado,
vigente y de alcance exacto; `--human-approved` no lo reemplaza.

## Límites, reintentos y auditoría

- Hay límites independientes para entrada, cuerpo de respuesta y tokens de
  salida.
- Cada intento tiene timeout y toda la operación tiene un plazo total.
- La cancelación activa cierra la conexión en curso.
- Sólo se reintentan fallos locales temporales y estados HTTP recuperables, con
  backoff acotado.
- Los tokens se marcan como `provider-reported` cuando el servidor entrega
  `usage`; en otro caso se registran como `estimated`.
- El costo siempre se registra como `0` con fuente `local-zero-cost`.
- La bitácora v2 guarda estado, intentos, duración, estado HTTP, tamaños, hashes
  y métricas; nunca guarda prompts, respuestas privadas, errores crudos ni
  variables de entorno.

Las pruebas usan un transporte falso y conexiones simuladas: CI no necesita un
modelo instalado ni realiza tráfico de red real.
