# Ejecución segura de ChatGPT / OpenAI Responses API

`chatgpt-run` es la frontera de red para un endpoint HTTPS compatible con la
API Responses de OpenAI. No habilita todavía el orquestador multiproveedor.

## Contrato de seguridad

Antes de cada intento de red, la frontera vuelve a comprobar:

- que la rama activa coincide con la declarada y no es `main`;
- que `allow_remote=true` y que no se solicitó `private-context` ni
  `--local-only`;
- que el plan sigue seleccionando el proveedor `chatgpt` y su adaptador;
- que la aprobación HMAC-SHA-256 es válida, vigente y coincide exactamente con
  tarea, rama, modo, capacidades y presupuesto cuando la política la exige.

`--human-approved` no reemplaza el archivo firmado en esta frontera. El fallo
del primer evento de auditoría también bloquea la conexión.

## Credencial y configuración

La configuración pública está en `config/chatgpt.toml`. La credencial se toma
de la variable indicada por `credential_env`, que por defecto es
`OPENAI_API_KEY`. El valor nunca se imprime ni se escribe en la bitácora. No se
deben guardar claves en el TOML, el prompt, argumentos de CLI o archivos Git.

El endpoint debe usar HTTPS, terminar en `/v1/responses` y pertenecer a
`allowed_hosts`; la configuración pública permite sólo `api.openai.com` por
defecto. El cuerpo JSON se envía directamente por HTTP; el prompt no forma parte
de la línea de comandos. La petición establece `store=false` para no solicitar
almacenamiento de la respuesta por la API. El transporte no hereda proxies del
entorno ni sigue redirecciones, para evitar reenviar la cabecera de autorización
a otro destino.

## Límites, reintentos y cancelación

La integración impone límites separados para entrada, respuesta, tokens de
salida, tiempo por intento, tiempo total y número de reintentos. Sólo reintenta
fallos temporales de red y estados HTTP recuperables. Usa `Retry-After` cuando
es válido y acotado; en su ausencia aplica espera exponencial limitada. Errores
de autenticación, permisos, solicitud, cuota o gasto requieren intervención y
no se reintentan indefinidamente.

La cancelación se comprueba antes de cada intento y durante la espera. Una
petición que ya está dentro de la biblioteca HTTP termina por su timeout
acotado; no abre un segundo intento si la cancelación o el plazo total vencen.

## Respuesta, métricas y auditoría

El texto de respuesta sólo vive en memoria y se omite de `to_dict()`, la CLI y
la bitácora. Los errores del proveedor también se reducen a códigos seguros.
La bitácora v2 registra inicio y resultado, duración, estado HTTP sanitizado,
intentos, tamaños, hashes, timeout/cancelación y uso.

Los tokens se marcan `provider-reported` cuando aparecen en `usage`; de lo
contrario se conservan las estimaciones del plan. Un endpoint compatible puede
reportar `cost_usd`; si no lo hace, el costo queda explícitamente marcado como
`estimated`.

## Uso

Guarda el prompt en `.ai-workspace/`, configura `OPENAI_API_KEY` fuera del
repositorio y ejecuta, por ejemplo:

```bash
python -m ai_workspace.cli chatgpt-run \
  --risk medium --scope medium --depth standard \
  --branch feature/mi-cambio \
  --task-id chatgpt-001 \
  --prompt-file .ai-workspace/prompt.txt
```

Las tareas que requieren aprobación deben añadir `--approval-file` y, si no se
usa la ruta predeterminada, `--approval-key-file`.

Las pruebas usan un transporte falso y nunca necesitan red, una cuenta de
OpenAI o una credencial real.

## Referencias oficiales

- [Inicio rápido de la API de OpenAI](https://developers.openai.com/api/docs/quickstart)
- [Crear una respuesta](https://developers.openai.com/api/reference/resources/responses/methods/create)
- [Errores y reintentos](https://developers.openai.com/api/docs/guides/error-codes)
- [Seguridad de claves de API](https://help.openai.com/en/articles/5112595-best-practices-for-api-key-safety)
