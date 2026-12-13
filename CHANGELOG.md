# Registro de cambios

Este proyecto sigue [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/)
y usará [Versionado Semántico](https://semver.org/lang/es/) cuando publique su
primera versión.

## [Sin publicar]

## [0.1.0] - 2026-12-12

### Añadido

- Registro portable de Agent Skills con descubrimiento progresivo y validación.
- Registro de proveedores y planificación segura para ChatGPT, Gemini CLI y
  agentes locales.
- Frontera de adaptadores con simulación sanitizada y sin ejecución externa.
- Bitácora local encadenada para medir tokens, caché, costo, rondas, proveedor y
  aprobaciones sin conservar prompts ni respuestas.
- Aprobaciones HMAC con alcance exacto, caducidad y verificación previa para
  simulaciones sensibles.
- Ejecución local controlada con programas permitidos, `shell=False`, entorno
  sanitizado, timeout, cancelación, límites y auditoría de proceso.
- Ejecución real de Gemini CLI detrás del adaptador seguro, con detección por
  rutas absolutas, versión mínima, métricas diferenciadas y pruebas sin red.
- Ejecución real de ChatGPT mediante un endpoint HTTPS compatible con OpenAI
  Responses, credencial efímera, revalidación HMAC, límites, reintentos acotados
  y pruebas con transporte falso.
- Backend LLM local compatible con OpenAI Chat Completions para Ollama, Jan y
  servidores equivalentes, limitado a loopback, sin credenciales ni proxies,
  con soporte privado/local-only y costo `$0.00`.
- Orquestador operativo multiproveedor con fallback explícito, aprobaciones HMAC
  por destino, recálculo presupuestario, cancelación y auditoría v2 sanitizada.
- Subcomando `doctor` de solo lectura para validar entorno, proveedores, Git,
  credenciales booleanas y la integridad de la bitácora v2 sin exponer secretos.
- Habilidades iniciales para clasificación automática y desarrollo gobernado.
- Política automática con modos `fast`, `balanced` y `quality`.
- Clasificación por riesgo, alcance, profundidad y criticidad.
- Límites de tokens, costos, caché y escalamiento con aprobación humana.
- Resúmenes estructurados sanitizados y memoria local aislada por workspace con
  SQLite/FTS5, búsqueda offline y reanudación concisa desde la CLI.
- Flujo de ramas, plantillas de colaboración y controles del repositorio.
