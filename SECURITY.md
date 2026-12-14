# Política de seguridad

## Reportar una vulnerabilidad

No publiques secretos ni detalles explotables en un issue. Usa **Security >
Advisories > Report a vulnerability** en GitHub o contacta privadamente al
propietario del repositorio.

Incluye, cuando sea posible:

- componente y versión o commit afectado;
- impacto y condiciones necesarias;
- pasos mínimos para reproducirlo;
- mitigación conocida;
- evidencia sanitizada, sin credenciales reales.

## Respuesta

El propietario confirmará la recepción, clasificará severidad y alcance, y
preparará la corrección en una rama privada o `hotfix/*`. Una vulnerabilidad
crítica exige aprobación humana y no se considera resuelta hasta que existan una
prueba de regresión y una estrategia de rotación para cualquier secreto expuesto.

## Alcance de seguridad

- motor de clasificación y autorización;
- configuración de tokens y costos;
- integración con ChatGPT, Gemini CLI y agentes locales;
- manejo de credenciales, caché, registros y contenido externo;
- claves locales y registros de aprobación humana;
- procesos locales, listas de ejecutables, límites y entorno sanitizado;
- Gemini CLI con ruta absoluta, versión mínima, `shell=False`, entrada por
  `stdin`, credenciales del proveedor permitidas explícitamente y salida privada;
- ChatGPT por HTTPS con credencial efímera, revalidación HMAC antes de cada
  intento, timeout total y reintentos acotados;
- backend LLM local limitado a `127.0.0.1`, `localhost` o `::1`, sin proxies,
  redirecciones ni credenciales, con revalidación HMAC y costo `$0.00`;
- API interna Fail-Safe en loopback o interfaces privadas Tailscale/WireGuard,
  con token de dispositivo, rate limiting, kill switch y aprobaciones anti-replay;
- pipeline Push-to-Talk local sin persistencia de audio ni transcripciones;
- automatizaciones y flujos de GitHub.

No se aceptan credenciales reales en pruebas. Usa valores claramente ficticios y
revoca de inmediato cualquier secreto enviado por error.

La clave HMAC de aprobaciones debe permanecer en `.ai-workspace/`, con acceso
limitado mediante el sistema operativo. Si se copia o expone, deja de emitir
aprobaciones, elimina la clave comprometida y genera una nueva.

El adaptador de Gemini sólo reenvía variables de autenticación específicas del
proveedor. No hereda el entorno general y no admite `private-context` ni
`--local-only`. La salida y los errores del proceso son transitorios; la CLI y la
bitácora conservan únicamente códigos, tamaños, hashes y métricas sanitizadas.

El adaptador de ChatGPT lee únicamente la variable de credencial configurada,
no hereda ni transmite el resto del entorno y rechaza contexto privado o local.
La respuesta, los cuerpos de error y la credencial permanecen fuera de la CLI y
de la bitácora; sólo se conservan metadatos acotados y hashes. El transporte no
hereda proxies ni sigue redirecciones del proveedor.

El backend LLM local fuerza `allow_remote=false` y acepta contexto privado sólo
por una conexión directa de loopback. Rechaza IPs LAN/públicas, URLs con
credenciales, redirecciones y proxies ambientales. No envía cabecera de
autorización; prompts, respuestas y errores crudos permanecen fuera de la CLI y
de la bitácora v2.

## Operación segura de API y voz

Ejecuta `python -m ai_workspace.cli api-serve --dry-run` antes de
`python -m ai_workspace.cli api-serve`. La API sólo puede escuchar en
`127.0.0.1` o en una interfaz privada Tailscale/WireGuard verificada; debe fallar
de forma cerrada ante `0.0.0.0`, IPs LAN/públicas o una configuración de túnel
inválida. Mantén el rate limiting activo y usa el kill switch ante cualquier
incidencia.

El token de dispositivo reside en `.ai-workspace/api.token`, fuera de Git y con
permisos mínimos del sistema operativo. No lo incluyas en comandos compartidos,
logs ni diagnósticos. Si se expone, detén el servicio y rótalo. Las aprobaciones
remotas tienen TTL máximo de 300 segundos, bloquean `main` y acciones
destructivas, y registran cada nonce de forma atómica; una repetición se rechaza
con `409 nonce_replayed`.

Usa `python -m ai_workspace.cli voice-status` para comprobar dependencias y
`python -m ai_workspace.cli voice-simulate` para validar el flujo sin conservar
contenido. El audio y las transcripciones se procesan sólo en memoria y nunca
deben escribirse en archivos, bitácoras, cachés o telemetría. Los intents de voz
expuestos por la API permanecen limitados a operaciones de solo lectura.
