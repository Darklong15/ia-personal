# `ia-personal`

> **Asistente personal modular en Python (3.11+) con enfoque _local-first_, gobernanza estricta, aprobaciones firmadas con HMAC-SHA-256 y control de costos.**

`ia-personal` no es un chatbot genérico: es un espacio de trabajo inteligente (_AI Workspace_) diseñado para organizar, investigar, documentar y asistir en el desarrollo de proyectos personales, académicos y técnicos sin sacrificar privacidad ni perder el control sobre qué se ejecuta, dónde se ejecuta y cuánto cuesta.

---

## Por qué existe este proyecto

La mayoría de los agentes autónomos ejecutan comandos directamente en la terminal, filtran contexto sensible hacia APIs externas o consumen cuota sin límites claros. `ia-personal` resuelve eso separando estrictamente la **decisión** de la **ejecución real**:

- **Seguridad verificable:** Toda ejecución cruza una frontera de adaptadores con lista blanca explícita, `subprocess.Popen(..., shell=False)`, entrada por `stdin`, entorno sanitizado y aprobaciones humanas firmadas con **HMAC-SHA-256**.
- **Privacidad _local-first_:** Las tareas marcadas como `private-context` o `local-only` tienen prohibido salir a APIs remotas (`allow_remote=false`) y permanecen en ejecución local.
- **Bitácora encadenada v2 sin fugas:** Registra ciclo de vida, duración, métricas y hashes encadenados. Nunca guarda prompts completos, respuestas privadas ni secretos.
- **Control real de Git:** Todo desarrollo entra por ramas `feature/*`, `fix/*` o `docs/*` hacia `develob`. La rama `main` permanece protegida y bloqueada ante ejecución automática.
- **Control de presupuesto y modos:** Clasifica automáticamente cada tarea para evitar gastar cuota de modelos complejos en trabajo rutinario.

---

## Sistema de modos de ejecución

El modo predeterminado es `auto`, que evalúa riesgo, alcance, profundidad y criticidad para elegir el nivel adecuado (aunque el usuario también puede elegirlo manualmente sin evadir los candados de seguridad):

| Modo           | Cuándo se usa                                                        | Enfoque operativo                                                             |
| :------------- | :------------------------------------------------------------------- | :---------------------------------------------------------------------------- |
| **`fast`**     | Correcciones, mensajes, consultas rápidas, resúmenes cortos          | Contexto acotado, mínima latencia y preferencia por ejecución local           |
| **`balanced`** | Tareas técnicas moderadas, documentación, cambios pequeños de código | Equilibrio entre costo, velocidad y pruebas automatizadas                     |
| **`quality`**  | Arquitectura, auditorías de seguridad, cambios críticos o complejos  | Planeación detallada, verificación estricta y aprobación humana HMAC          |
| **`auto`**     | Predeterminado                                                       | Clasificación automática con explicación breve de modo, presupuesto y riesgos |

---

## Estado actual vs. Hoja de ruta

> Este proyecto se encuentra en desarrollo activo sobre la rama `develob`. La documentación distingue explícitamente lo implementado de lo planificado.

### Implementado en `develob`

- CLI unificada (`python -m ai_workspace.cli`) con los subcomandos `classify`, `plan`, `dry-run`, `local-run`, `local-llm-run`, `gemini-run`, `chatgpt-run`, `audit`, `approvals`, `providers` y `skills`.
- Motor de políticas (bloqueo de `main`, control de presupuestos, `allow_remote` y aislamiento `private-context` / `local-only`).
- Registros de aprobación humana firmados con **HMAC-SHA-256** (alcance exacto y vigencia).
- Bitácora encadenada v2 sanitizada (cero fugas de prompts o secretos).
- Adaptador de ejecución local controlado (`local-run`, `shell=False`, `cwd` acotado, entorno sanitizado, `timeout`, cancelación y límites de E/S).
- Adaptador de ejecución segura para Gemini CLI (`gemini-run`, detección de binario, validación de versión, entrada por `stdin` y pruebas con proceso falso).
- Adaptador HTTPS compatible con OpenAI Responses (`chatgpt-run`, credencial
  efímera, aprobación HMAC, timeout total, reintentos acotados y pruebas con
  transporte falso).
- Backend LLM local compatible con OpenAI Chat Completions (`local-llm-run`),
  limitado estrictamente a loopback, sin proxies, redirecciones ni credenciales,
  apto para `private-context` / `local-only` y con costo registrado en `$0.00`.
- Plantillas genéricas de memoria y seguimiento por espacio de trabajo en `docs/templates/`.
- Integración continua en GitHub Actions (`Python 3.11`, `3.12` y `3.13`) con `unittest` y `scripts/check_repository.py`.

### Próximas fases

- **Fase 1 — Adaptadores completos:** Cerrada con ejecución local, Gemini CLI,
  ChatGPT y backend LLM local para Ollama/Jan.
- **Fase 2 — Cerebro estable (`v0.1.0`):** Orquestador por roles (`explore` / `implementer` / `planner`), aprobación interactiva HMAC en CLI, memoria local con **SQLite + FTS5** (`ai resume`) y diagnóstico (`ai doctor`).
- **Fase 3 — Nodo Central y Voz Local:** API interna (FastAPI) accesible únicamente por túnel privado (**Tailscale / WireGuard**) con regla _Fail-Safe_ (`127.0.0.1`) y voz local (`faster-whisper` + `Piper TTS`).
- **Fase 4 y posteriores — Hardware y Distribución:** Compañero físico 2 en 1 (_Push-to-Talk_ sobre ESP32 / app puente Android), empaquetado modular por _extras_ en `pyproject.toml` y panel de escritorio ligero (Tauri).

---

## Instalación rápida (entorno de desarrollo)

Requisitos: **Python 3.11+** y **Git**.

```bash
git clone [https://github.com/Darklong15/ia-personal.git](https://github.com/Darklong15/ia-personal.git)
cd ia-personal
git switch develob
python -m venv .venv
```

Activa el entorno virtual:

- **Windows (PowerShell):**
  ```powershell
  .\.venv\Scripts\Activate.ps1
  ```
- **Linux / macOS:**
  ```bash
  source .venv/bin/activate
  ```

Instala el paquete en modo editable:

```bash
pip install -e .
```

---

## Validación y pruebas

Todas las pruebas automáticas operan con procesos falsos y modos deterministas, sin depender de credenciales ni servicios de pago:

```bash
python -m unittest discover -s tests -v
python scripts/check_repository.py
python -m ai_workspace.cli skills validate
python -m ai_workspace.cli providers validate
```

---

## Documentación del proyecto

- [`ARCHITECTURE.md`](ARCHITECTURE.md) — Diagrama del sistema, capas del núcleo, frontera de seguridad y hoja de ruta.
- [`DECISIONS.md`](DECISIONS.md) — Índice de ADRs técnicos (`docs/adr/`) y decisiones estratégicas (`ADR-001` a `ADR-008`).
- [`docs/templates/`](docs/templates/) — Plantillas genéricas (`PROJECT_CONTEXT.md`, `TASKS.md`, `LESSONS.md`).
- [`docs/chatgpt-execution.md`](docs/chatgpt-execution.md) — Frontera segura,
  configuración y límites de `chatgpt-run`.
- [`docs/local-llm-execution.md`](docs/local-llm-execution.md) — Configuración
  loopback-only para Ollama, Jan y servidores locales equivalentes.
- [`SECURITY.md`](SECURITY.md) — Política de seguridad, aislamiento de contextos y manejo de secretos.
- [`CONTRIBUTING.md`](CONTRIBUTING.md) — Flujo de ramas, _Conventional Commits_ y requisitos de Pull Request.
- [`CHANGELOG.md`](CHANGELOG.md) — Historial de versiones y cambios.

---

## Aislamiento público / privado

Este repositorio contiene únicamente el motor genérico, políticas base, pruebas y plantillas. Cualquier configuración real de proyectos personales, académicos o empresariales, así como archivos `.env` y credenciales, debe mantenerse siempre fuera del repositorio.
