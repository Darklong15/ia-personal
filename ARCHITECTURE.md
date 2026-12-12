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
    U[Usuario / CLI / Voz futura] --> CLI[CLI: src/ai_workspace/cli.py]
    CLI --> CLS[Clasificador y Modos<br/>fast / balanced / quality]
    CLS --> MEM[(Memoria Local<br/>Markdown + SQLite FTS5)]
    CLS --> GATE{Frontera de Seguridad<br/>Bloqueo en main · Revalidación<br/>Firma HMAC-SHA-256}

    GATE -->|Aprobado / Permitido| ORCH[Orquestador de Ejecución]
    GATE -->|Rechazado| LOG[(Bitácora Encadenada v2<br/>Metadatos y hashes)]

    ORCH --> A1[Adaptador Local<br/>shell=False · Implementado]
    ORCH --> A2[Adaptador Gemini CLI<br/>stdin seguro · Implementado]
    ORCH --> A3[Adaptador ChatGPT / OpenAI API<br/>HTTPS seguro · Implementado]
    ORCH --> A4[Backend Local LLM<br/>Ollama / Jan · private-context]

    A1 & A2 & A3 & A4 --> LOG

    subgraph Fase 3 y Hardware
        API[API Interna FastAPI<br/>Regla Fail-Safe: 127.0.0.1]
        VPN[Túnel Privado<br/>Tailscale / WireGuard]
        VOICE[Voz Local<br/>faster-whisper + Piper TTS]
        HW[Compañero Físico 2 en 1<br/>ESP32 / App Puente Android]
    end

    HW <--> VPN <--> API <--> CLI
    API <--> VOICE
```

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

| Capa                                    | Responsabilidad                                                                                                                                                     | Estado actual |
| :-------------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------ | :------------ |
| **CLI (`src/ai_workspace/cli.py`)**     | Comandos `classify`, `plan`, `dry-run`, `local-run`, `local-llm-run`, `gemini-run`, `chatgpt-run`, `audit`, `approvals`, `providers` y `skills`.                    | Implementado  |
| **Clasificador y Modos**                | Evalúa riesgo, alcance, profundidad y criticidad para asignar modo (`fast`, `balanced`, `quality`) con soporte para selección manual.                               | Implementado  |
| **Motor de Políticas**                  | Bloquea cualquier ejecución sobre `main`, controla límites presupuestarios y hace cumplir `allow_remote`, `private-context` y `local-only`.                         | Implementado  |
| **Aprobaciones Firmadas**               | Genera y verifica registros de autorización humana firmados con **HMAC-SHA-256**, alcance exacto y expiración (TTL).                                                | Implementado  |
| **Bitácora Encadenada v2**              | Registra ciclo de vida, duración, códigos de salida, métricas y hashes encadenados. **Prohibido persistir prompts completos, respuestas privadas o secretos.**      | Implementado  |
| **Adaptador Local (`local-run`)**       | Ejecución aislada con lista blanca explícita, `shell=False`, entrada por `stdin`, `cwd` acotado, entorno sanitizado, `timeout`, cancelación y límites de E/S.       | Implementado  |
| **Adaptador Gemini CLI (`gemini-run`)** | Integración segura detrás de la frontera de adaptadores con detección de binario, validación de versión, entrada por `stdin`, métricas y pruebas con proceso falso. | Implementado  |
| **Adaptador ChatGPT (`chatgpt-run`)**   | Cliente HTTPS Responses con credencial efímera, revalidación HMAC, timeout total, reintentos acotados, métricas y transporte falso.                                | Implementado  |
| **Backend LLM local (`local-llm-run`)** | Cliente OpenAI Chat Completions limitado a loopback, sin proxy, redirecciones o credenciales; acepta contexto privado y registra costo `$0.00`.                    | Implementado  |
| **Validación y Calidad**                | Suite `unittest`, `scripts/check_repository.py`, `skills validate` y `providers validate`.                                                                          | Implementado  |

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

### Fase 2 — Cerebro estable (`v0.1.0`)

- **Orquestador (`feature/execution-orchestrator`):** Enrutamiento por modo y roles (`explore` local → `implementer` → `planner`) más revisión independiente con contexto limpio.
- **Aprobación interactiva HMAC en CLI:** Resumen legible en terminal con firma al vuelo tras confirmación humana.
- **Memoria local (`SQLite + FTS5`) y `ai resume`:** Indexación offline de archivos Markdown por espacio de trabajo.
- **Diagnóstico (`ai doctor`):** Verificación de entorno, Git, modelos locales, presupuesto e integridad de la bitácora v2.

### Fase 3 — Nodo Central y Voz Local

- **API interna (FastAPI):** Endpoints acotados para consultas, resúmenes (`ai brief`) y aprobaciones HMAC con TTL corto y _nonce_.
- **Túnel privado + regla _Fail-Safe_:** Acceso remoto exclusivamente vía **Tailscale o WireGuard** (_zero port-forwarding_); si el túnel no está activo y autenticado, la API escucha únicamente en `127.0.0.1`.
- **Motor de voz local:** `faster-whisper` (STT) y `Piper TTS` (TTS) sin persistir audios privados.

### Fase 4 y posteriores — Hardware y Distribución

- **Compañero Físico 2 en 1:** Cliente ligero (ESP32-S3 / M5Stack con pantalla 240×240 y botón _Push-to-Talk_) acoplable a base de escritorio y desmontable con app puente Android (audio por audífonos TWS y cola _store-and-forward_ offline).
- **Empaquetado modular y panel local:** Instalación por _extras_ en `pyproject.toml` (`[files]`, `[local,voice,avatar]`, `[web-bots]`, `[all]`) e interfaz de escritorio ligera (Tauri) sobre la API local.
