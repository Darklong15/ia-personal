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
