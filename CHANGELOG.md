# Registro de cambios

Este proyecto sigue [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/)
y usa [Versionado Semántico](https://semver.org/lang/es/).

## [Sin publicar]

## [0.6.0] - 2026-12-27

### Añadido

- Chat web con streaming de Ollama, indicador de actividad y cancelación
  acotada para proveedores remotos. El panel de Desarrollo pasó a un cajón
  compacto (PR #77).
- Character Engine v2 con composición de capas, poses por emoción, perfiles
  de rendimiento `desktop`, `embedded` y `lite`, y validación offline con
  `face-packs validate`. Se mantiene la compatibilidad con packs v1.0
  (PRs #78–#80).
- Motor orgánico PAD con transiciones de expresión, y Avatar Studio con
  galería, personalización en vivo, ajustes persistentes por pack, perfiles
  con nombre, deshacer/rehacer, monitor FPS, exportación e importación JSON con
  vista previa y Companion Dock (PRs #82–#84).
- D4.3a: contrato de capas 1.0 con identificadores persistentes por rol y
  presupuestos de composición por perfil. D4.3b: editor visual de capas v2
  con ajustes en vivo, restauración individual o del pack e integración
  con perfiles JSON (PRs #88–#89).
- D5.1: lip-sync a partir de la amplitud del WAV de voz en RAM. El chat web
  sincroniza audio y boca con el reloj de `AudioContext` y comparte la
  temporización con el simulador y Companion Dock (PR #86).
- D5.2: respiración, parpadeo y mirada contextual en modo procedural y en
  las capas móviles v2, adaptados al perfil de rendimiento y a la preferencia
  de movimiento reducido (PR #86).

### Corregido

- La ruta predeterminada de Character Packs se resuelve desde la raíz del
  checkout aunque el comando se ejecute desde otro directorio (PR #80).
- `chat-ui` y `voice-status` resuelven por defecto
  `.ai-workspace/voice.local.toml` si existe. `voice-status --probe-v14`
  comprueba la síntesis real en RAM y devuelve un diagnóstico sanitizado
  (PR #87).
- V14 protege el tramo final de voz durante la compresión DSP y añade
  silencio al WAV para conservar la última sílaba durante la reproducción.
  El chat recupera el texto y la emoción de respuestas JSON con cierres
  incompletos o mal formados (PR #90).

### Calidad

- El corte integra 508 pruebas automatizadas. El núcleo conserva
  `dependencies = []` y el contrato de expresión v1.0.

## [0.5.0] - 2026-12-24

### Añadido

- Modo Programador completo: contexto de código y `git diff` por workspace
  en solo lectura (`code_context.py`); ejecutor gobernado de pruebas con lista
  blanca y envío manual de fallos al chat (`code_test_runner.py`); parches
  revisables en formato `unified_diff`, con confirmación, bloqueo de `main`,
  verificación SHA-256, respaldos atómicos y deshacer (`code_patches.py`).
- Subcomando `launch` y lanzador de un clic en Windows
  (`scripts/start-ia-personal.cmd`); apertura predeterminada en ventana
  independiente (`--window-mode app`) y ocho acciones reales deterministas
  desde el chat con tarjetas de confirmación (`chat_actions.py`).

### Cambiado

- AI Workspace de tres zonas y siete módulos reales, con activos web
  modularizados en `src/ai_workspace/web_assets/`. Design System con cuatro
  temas (Midnight, Cyber, Graphite y Studio Light), modos adaptativos
  (Conversación, Desarrollo y Productividad), paneles plegables y paleta
  de comandos `Ctrl + K`.
- Transiciones emocionales continuas mediante los ejes PAD y trama
  *halftone* cacheada (`face_simulator.py` y `canvas.js`).

### Seguridad

- Lista blanca estricta de activos web y CSP reforzada. Las pruebas de código
  se ejecutan por solicitud explícita; los parches y las acciones reales
  requieren revisión y confirmación antes de aplicarse.

### Calidad

- Corte de los PRs #66–#74 desde v0.4.0: 438 pruebas automatizadas y
  146 archivos de texto validados. El núcleo conserva `dependencies = []`.

## [0.4.0] - 2026-12-20

### Añadido

- Cambio de workspace en caliente en `chat-ui` desde
  `.ai-workspace/workspaces/<nombre>` y enrutamiento multi-IA gobernado
  por la política del proyecto (PR #53 y #54).
- Vistas interactivas tipo Troko en el lienzo 240×240 (`Rostro`, `Pomodoro`,
  `Hoy`, `Hábitos` y `Recordatorios`), con estado local sanitizado (PR #56).
- Comandos `brief` y `rescue` en `daily_brief.py` para generar resúmenes
  ejecutivos diarios y planes de recuperación de foco en solo lectura,
  con enriquecimiento opcional mediante `--smart` en loopback (PR #60).
- Paneles de solo lectura Brief, Rescue y Organize en `chat-ui` mediante
  los endpoints loopback `/api/brief`, `/api/rescue`,
  `/api/organize/audit` y `/api/organize/preview` (PR #61).

### Cambiado

- Organizador Adaptativo v1.3 con auditoría de solo lectura (`--audit`),
  autodetección de perfiles (`inbox`, `media`, `workspace`, `project`),
  categorías `installers` y `databases` y soporte de audio `.ogg`. Project
  Advisor reconoce `astro`, `react-vite`, `node-monorepo`, `static-web`,
  `python`, `php-laravel`, `rust` y `go`. La limpieza de residuos del
  proyecto requiere activar `--clean-project-noise`. La opción `--smart`
  usa un LLM estrictamente en loopback ($0), con validación fail-closed
  y fallback determinista (PR #57, #58 y #59).

### Corregido

- El estado `speaking` del rostro sigue la reproducción real del audio
  (PR #56).

### Seguridad

- El enrutamiento de `chat-ui` bloquea de forma fail-closed los destinos
  externos para proyectos `private-context` y `local-only` (PR #53 y #54).
- El organizador protege automáticamente los archivos sensibles sin leer
  su contenido (PR #57–#59). Los paneles HTTP de `chat-ui` son de solo
  lectura y nunca mueven ni borran archivos (PR #61).

## [0.3.0] - 2026-12-16

### Añadido

- Adaptador neuronal opcional `Qwen3TtsEngine` mediante `[voice-gpu]`, con el
  perfil retrocompatible `jarvis_clasico` y la identidad persistente
  `v14_fusion_equilibrada` en modo `voice_clone` con caché en RAM. La cadena
  DSP V14 v1.0.0 se ejecuta en RAM. `piper` sigue siendo el backend por defecto.
- Contrato Emocional y Estados Operativos v1.0 en `voice_emotion.py`, con
  15 emociones y 10 estados operativos independientes. `voice-expression`
  permite inspeccionar la expresión resultante.
- Simulador de ojos digitales de 240×240 a 60 FPS en `face_simulator.py` y
  `face_style.py`. `face-simulate` funciona offline en loopback e incluye
  formas expresivas, accesorios animados, presets combinados y carga segura
  de Character Packs 2D locales fuera de Git.
- Puente `chat-live` en `conversation_bridge.py` con Ollama en loopback,
  memoria del workspace de solo lectura, rostro 240×240 y voz en RAM
  (`off`, `piper`, `v14`). El micrófono Push-to-Talk usa `sounddevice` y
  `faster-whisper` en RAM. Las skills se activan en sesión con `/skills`,
  `/skill` y `/skill off`. El perfil local `USER_PROFILE.md` parte de
  `docs/templates/USER_PROFILE.md`. La memoria durable auditable
  (`/remember`, `/memory`, `/forget`) se guarda aparte de la bitácora v2.
- Consola web `chat-ui` en `web_chat_ui.py`, offline en `127.0.0.1:8766`,
  con rostro 240×240 y packs locales, chat formateado con botón de copia,
  selectores de skill, voz y modelo, micrófono Push-to-Talk y panel de
  memoria auditable. Usa la biblioteca estándar.
- Catálogo ampliado a siete Agent Skills portables validadas. A
  `automatic-mode` y `repository-development` se suman `skill-creator`,
  `diagram-design`, `infra-cpanel-dns-migration`, `infra-nas-docker-ops` y
  `network-wifi-readonly-audit`.
- Organizador `organize` en `file_organizer.py` y `config/organize.toml`,
  con vista previa de solo lectura, normalización de nombres, cuarentena de
  duplicados por SHA-256 y reversión por lote mediante `--undo`.

### Seguridad

- V14 verifica por SHA-256 la referencia de voz local fuera de Git y bloquea
  la clonación si la verificación falla.
- El contrato emocional aplica degradación fail-closed a `neutral` para
  entradas emocionales inválidas. El simulador y la consola web se limitan a
  loopback. El renderizado del chat incluye protección contra XSS.
- El modo interactivo de `organize` exige confirmación explícita y falla de
  forma cerrada ante una aprobación inválida. Los duplicados se mueven a
  cuarentena y `--undo` verifica hashes antes de restaurar.
- `automatic-mode` y `repository-development` incorporan reglas
  anti-complacencia al revisar evidencia y comunicar límites.

### Corregido

- `chat-ui` interpreta respuestas JSON y HTML con un parser resiliente y
  refleja en el prompt el estado real de la sesión.
- Se evitan falsos positivos de `[REDACTED]` en `viewBox` y se muestran
  diagnósticos de voz que indican cómo resolver fallos de configuración.

## [0.2.0] - 2026-12-13

### Añadido

- API interna opcional mediante el extra `[api]`, con autenticación por token de
  dispositivo, rate limiting, kill switch y los endpoints `GET /health`,
  `GET /v1/doctor` y `GET /v1/workspaces/{workspace}/resume`.
- Consulta remota de contexto con `GET /v1/workspaces/{workspace}/brief` y
  `GET /v1/workspaces/{workspace}/search`.
- Verificación de aprobaciones HMAC mediante `POST /v1/approvals/verify`, con TTL
  máximo de 300 segundos y registro SQLite atómico contra repetición de nonces.
- Pipeline de voz local opcional mediante el extra `[voice]`, configuración en
  `config/voice.toml`, Push-to-Talk en memoria y los comandos `voice-status` y
  `voice-simulate`.
- Integración de voz de extremo a extremo con `POST /v1/voice/transcribe`,
  `POST /v1/voice/synthesize` y `POST /v1/voice/command`, limitada a intents de
  solo lectura y cubierta por una prueba offline.
- Comandos `api-serve --dry-run` y `api-serve` para validar e iniciar el nodo
  central sin convertir las dependencias opcionales en requisitos del núcleo.

### Seguridad

- Regla Fail-Safe para escuchar únicamente en `127.0.0.1` o mediante una
  interfaz privada Tailscale/WireGuard; las configuraciones inseguras fallan de
  forma cerrada.
- Bloqueo duro de operaciones sobre `main` y acciones destructivas en la
  verificación remota de aprobaciones.
- Política de cero persistencia para audio y transcripciones del pipeline de
  voz local.

### Corregido

- Resolución diferida de `Request` en el adaptador FastAPI, documentación
  interactiva desactivada con respuesta `404` y cobertura ASGI real.
- Decodificación WAV PCM completamente en memoria a 16 kHz mono `float32`, con
  carga diferida de `numpy` para compatibilidad con PyAV 19 y posteriores.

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
