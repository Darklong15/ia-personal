# Arquitectura de `ia-personal`

> **Rama de integración:** `develob` · **Rama estable protegida:** `main` (intacta)
>
> **Principios rectores:** _Local-first_, mínimo privilegio, frontera estricta de ejecución, trazabilidad verificable y control de costos.

---

## 1. Visión general del sistema

`ia-personal` es un asistente personal modular desarrollado en **Python 3.11+** diseñado para separar de forma estricta la **toma de decisiones y orquestación** de la **ejecución real**.

Ninguna acción sensible se ejecuta de manera directa: toda solicitud atraviesa clasificación de riesgo, motor de políticas, revalidación previa, aprobación humana firmada criptográficamente (**HMAC-SHA-256**) y auditoría sanitizada en una bitácora encadenada.

```mermaid
flowchart TD
    U[Usuario] --> CLI[CLI]
    U --> UI[Consola web local · chat-ui]
    U --> API[API interna · api_server.py]
    CLI --> CLS[Clasificador y modos]
    CLS --> GATE{Políticas · rama y presupuesto<br/>Aprobación HMAC cuando corresponde}
    GATE -->|Permitido| ORCH[Orquestador de ejecución]
    GATE -->|Rechazado| LOG[(Bitácora encadenada v2)]
    ORCH --> AD[Adaptadores<br/>Proceso local · LLM local · Gemini CLI · ChatGPT]
    AD --> LOG

    API --> GUARD[network_guard.py · loopback o túnel privado validado]
    GUARD --> APPROVAL[remote_approvals.py · firma y protección anti-replay]
    GUARD --> MEM[(Memoria local y resúmenes<br/>Markdown · SQLite FTS5)]
    CLI --> MEM
    CLI --> FACE[Simulador y estilos · 240×240]
    CLI --> CHAT[Puente conversacional · chat-live]
    UI --> CHAT
    CHAT --> FACE
    CHAT -->|Consulta de solo lectura| MEM
    CHAT --> NOTES[(Perfil y notas locales)]
    CHAT --> LLM[Ollama · loopback]
    CHAT --> VOICE[Voz en RAM · Piper o V14 opcional]
    API --> VOICE
    VOICE --> EMOTION[Contrato emocional v1.0]
    EMOTION --> FACE
    CLI --> FILES[Organizador · plan, cuarentena y reversión]
```

La API interna valida la interfaz antes de iniciar y gestiona las aprobaciones
remotas con firma, caducidad y nonces. El simulador y la consola web operan
estrictamente en loopback. El perfil y las notas durables del chat viven en
estado local separado de la bitácora v2.

---

## 2. Estructura del repositorio

El repositorio público conserva únicamente el motor genérico, políticas, validadores, pruebas y documentación. Toda configuración real con datos personales, académicos o empresariales vive fuera del repositorio.

```text
ia-personal/
├── .agents/               # Catálogo de skills reutilizables (SKILL.md)
├── .ai-workspace/         # Directorio controlado de ejecución y estado local
├── .github/               # Workflows de CI y validaciones automáticas
├── config/                # Configuraciones declarativas de políticas y proveedores
├── docs/
│   ├── adr/               # ADRs técnicos por módulo (0001 a 0007+)
│   └── templates/         # Plantillas genéricas de espacio de trabajo
├── scripts/               # Utilidades de auditoría (check_repository.py)
├── src/
│   └── ai_workspace/      # Núcleo Python (CLI, políticas, seguridad, adaptadores)
├── tests/                 # Suite automatizada (unittest, mocks y procesos falsos)
├── ARCHITECTURE.md        # Arquitectura del sistema y hoja de ruta técnica
├── DECISIONS.md           # Índice de ADRs y decisiones estratégicas
├── CHANGELOG.md           # Historial de cambios
├── CONTRIBUTING.md        # Reglas de contribución y flujo Git
├── SECURITY.md            # Política de seguridad y manejo de secretos
├── README.md              # Presentación general e instalación
└── pyproject.toml         # Metadatos y empaquetado modular (extras)
```

---

## 3. Capas del núcleo

| Capa | Responsabilidad | Estado |
| :--- | :--- | :--- |
| CLI (`cli.py`) | Entrada a clasificación, ejecución, diagnóstico, validación y utilidades locales. | Implementado |
| Clasificador y políticas | Selección de `fast`, `balanced` o `quality`, bloqueo de `main`, presupuesto, `allow_remote` y aislamiento de contexto privado. | Implementado |
| Aprobaciones firmadas | Autorizaciones HMAC-SHA-256 con alcance exacto y caducidad. | Implementado |
| Orquestador y adaptadores | Fallback explícito entre proceso local aislado, backend LLM en loopback, Gemini CLI por `stdin` y API HTTPS compatible con OpenAI. | Implementado |
| Bitácora encadenada v2 | Trazabilidad de eventos, métricas y hashes con metadatos sanitizados. | Implementado |
| API interna (`api_server.py`, `network_guard.py`, `remote_approvals.py`) | Consultas de solo lectura y verificación de aprobaciones remotas. Enlace Fail-Safe en loopback o interfaz privada validada, token de dispositivo y protección anti-replay. | Implementado |
| Voz (`voice_pipeline.py`, `voice_emotion.py`) | STT Push-to-Talk y síntesis en RAM, Piper por defecto, V14 en GPU opcional y contrato v1.0 de 15 emociones y 10 estados operativos. | Implementado |
| Interfaz visual (`face_simulator.py`, `face_style.py`, `canvas.js`) | Rostro 240×240 en loopback, Character Packs v1/v2, composición por perfil y Avatar Studio. | Implementado |
| Conversación (`conversation_bridge.py`, `web_chat_ui.py`) | Voz y micrófono opcionales, skills, perfil y notas auditables. `chat-ui` sirve en loopback, integra el cambio en caliente de workspace y el enrutamiento multi-IA gobernado, y expone Brief, Rescue y Organize en solo lectura. | Implementado |
| Workspaces (`workspace_manager.py`) | Gestiona los workspaces locales de `.ai-workspace/workspaces/<nombre>` para cambiarlos en caliente. | Implementado |
| Vistas Troko (`troko_views.py`) | Gestiona el estado local sanitizado de Rostro, Pomodoro, Hoy, Hábitos y Recordatorios en 240×240. El rostro sincroniza `speaking` con la reproducción de audio. | Implementado |
| Resumen y foco (`daily_brief.py`) | Compone el resumen diario y el plan de recuperación de foco en solo lectura, con inferencia opcional en loopback. | Implementado |
| Organizador (`file_organizer.py`) | Auditoría y vista previa de solo lectura, perfiles adaptativos, Project Advisor y asesoramiento opcional por LLM en loopback con fallback determinista. La CLI mantiene confirmación interactiva, cuarentena SHA-256 y reversión por lote. | Implementado |
| Memoria (`local_memory.py`, `context_summaries.py`) | Resúmenes sanitizados, índice Markdown con SQLite/FTS5, búsqueda offline y reanudación por workspace. | Implementado |
| Validación | `unittest`, `scripts/check_repository.py`, `skills validate` y `providers validate`. | Implementado |

---

## 4. Frontera de seguridad (Flujo obligatorio de ejecución)

Ningún adaptador local o remoto puede ejecutar procesos ni consumir APIs sin superar estos cinco controles en orden estricto:

1. **Verificación de rama Git:** Rechazo inmediato si la rama activa es `main`.
2. **Revalidación del plan:** Comprobación justo antes de ejecutar de que el plan sigue vigente y respeta `allow_remote`, presupuesto y aislamiento `private-context` / `local-only`.
3. **Verificación criptográfica:** Cuando la política requiere aprobación humana, se valida el registro firmado con **HMAC-SHA-256**, coincidencia exacta de alcance y vigencia. Banderas simples como `--human-approved` no sustituyen la firma al cruzar la frontera de ejecución.
4. **Aislamiento de proceso y datos:**
   - `shell=False` y lista explícita de argumentos (cero concatenación de comandos).
   - Transmisión de prompts únicamente mediante `stdin` (nunca en argumentos CLI).
   - Directorio de trabajo (`cwd`) restringido y entorno hijo sanitizado (sin heredar secretos ni el `PATH` general).
   - Límites estrictos de `timeout`, cancelación y bytes máximos en entrada/salida.
5. **Auditoría sanitizada:** Registro obligatorio del evento inicial (su fallo bloquea la ejecución) y del resultado final en la bitácora v2 sin filtrar datos confidenciales.

---

## 5. Espacios de trabajo y aislamiento de contexto

El sistema separa el conocimiento en espacios de trabajo independientes (por ejemplo: `personal`, `academic`, `business`):

- Cada espacio mantiene sus propios archivos Markdown de contexto (`PROJECT_CONTEXT.md`, `DECISIONS.md`, `TASKS.md`, `LESSONS.md`), a partir de las plantillas en `docs/templates/`.
- Los archivos `.env`, credenciales, rutas locales de equipos y datos de clientes o salud se mantienen siempre fuera del repositorio Git.
- Toda tarea etiquetada como `private-context` o `local-only` tiene prohibido el tráfico hacia APIs remotas (`allow_remote=false`) y se resuelve exclusivamente en local.

---

## 6. Validación y pruebas automatizadas

Antes de abrir o fusionar cualquier Pull Request hacia `develob`, se ejecutan obligatoriamente:

```bash
python -m unittest discover -s tests -v
python scripts/check_repository.py
python -m ai_workspace.cli skills validate
python -m ai_workspace.cli providers validate
```

Las pruebas automáticas de CI no dependen de servicios de pago ni credenciales reales; utilizan modos simulados deterministas y procesos falsos para cubrir éxito, rechazo en `main`, aprobación inválida/caducada, `timeout`, cancelación, límites de E/S y sanitización de entorno.

---

## 7. Hoja de ruta evolutiva

### Fase 1 — Adaptadores completos (Cerrada)

- **Adaptadores Local, Gemini CLI y ChatGPT (`local-run` / `gemini-run` / `chatgpt-run`):** Completados.
- **Backend Local LLM (`local-llm-run`):** Integración OpenAI-compatible para Ollama/Jan, restringida a loopback, a costo $0 y apta para modo `fast`, `private-context` y `local-only`.

### Fase 2 — Cerebro estable (`v0.1.0`, completada)

- **Orquestador (`feature/execution-orchestrator`):** Enrutamiento por modo y roles (`explore` local → `implementer` → `planner`) más revisión independiente con contexto limpio.
- **Aprobación interactiva HMAC en CLI:** Resumen legible en terminal con firma al vuelo tras confirmación humana.
- **Memoria local (`SQLite + FTS5`) y `ai resume`:** Indexación offline de archivos Markdown por espacio de trabajo.
- **Diagnóstico (`ai doctor`):** Verificación de entorno, Git, modelos locales, presupuesto e integridad de la bitácora v2.

### Fase 3 — Nodo central y voz local (`v0.2.0`, completada)

- **API interna (FastAPI):** Endpoints acotados para consultas, resúmenes (`ai brief`) y aprobaciones HMAC con TTL corto y _nonce_.
- **Túnel privado + regla _Fail-Safe_:** Acceso remoto exclusivamente vía **Tailscale o WireGuard** (_zero port-forwarding_); si el túnel no está activo y autenticado, la API escucha únicamente en `127.0.0.1`.
- **Motor de voz local:** `faster-whisper` (STT) y `Piper TTS` (TTS) sin persistir audios privados.

### Fase 4 — Experiencia local en PC (`v0.3.0`, completada)

- Voz neuronal GPU opcional, referencia V14 verificada por SHA-256 y contrato
  emocional v1.0.
- Simulador 240×240 y chat local en terminal y navegador, con Push-to-Talk,
  skills, perfil y memoria durable auditable.
- Catálogo de siete Agent Skills y organizador de archivos con cuarentena y
  reversión verificable.

### Fase 4B — Experiencia en PC (`v0.4.0`, completada)

- El enrutamiento de `chat-ui` bloquea destinos externos de forma fail-closed
  en proyectos `private-context` y `local-only`.
- Los endpoints loopback `/api/brief`, `/api/rescue`,
  `/api/organize/audit` y `/api/organize/preview` son de solo lectura.
  `chat-ui` nunca mueve ni borra archivos desde HTTP.
- El modo `--smart` en Brief, Rescue y Organize usa exclusivamente un LLM
  en loopback ($0), con fallback determinista.

### Fase 5 — AI Workspace y Modo Programador (`v0.5.0`, completada)

- Interfaz modular, lanzador de escritorio y acciones gobernadas.
- Contexto y diferencias Git en solo lectura, ejecución gobernada de pruebas
  y revisión de parches con confirmación y reversión.

### Character Engine v2, Avatar Studio y D5 (`v0.6.0`, completados)

- Character Engine v2 compone las capas de los packs locales por pose y por
  perfil de rendimiento. El contrato de capas 1.0 (D4.3a) define identificadores
  persistentes y presupuestos de composición. Los packs v1.0 siguen cargando
  como sprites completos.
- Avatar Studio comparte el renderizador de `chat-ui` y `face-simulate`.
  El editor visual (D4.3b) guarda los ajustes de capas v2 en el estado local y
  en perfiles JSON portables. Conserva la compatibilidad con perfiles previos.
- D5.1 calcula en RAM una envolvente de amplitud del WAV generado por Piper o
  V14. En el chat web, `AudioContext` marca el inicio del audio y el avance de
  la boca. Companion Dock y el simulador consumen la pista y su temporización
  por loopback.
- D5.2 aplica respiración, parpadeo y mirada contextual según el estado
  operativo y el perfil visual. Con movimiento reducido se desactiva el
  movimiento autónomo y se conserva el lip-sync a menor frecuencia. Se
  mantiene `ExpressionStateContract` v1.0.

### Siguientes pasos

- Pulido menor de la experiencia de voz local y de Brief.
- Previsualización y exportación de fotogramas RGB565 de 240×240 para
  ESP32-S3.

### Fases posteriores — Hardware y distribución

- Prototipo físico ESP32-S3 con pantalla 240×240 y botón Push-to-Talk.
- Trabajo posterior de empaquetado y distribución.
