# Registro de Decisiones Arquitectónicas (`DECISIONS.md`)

Este documento funciona como índice general de los ADRs técnicos implementados en `docs/adr/` y como registro de las decisiones estratégicas y de seguridad vigentes en `ia-personal`.

---

## Índice de ADRs técnicos por módulo (`docs/adr/`)

Decisiones detalladas ligadas a implementaciones ya integradas en `develob`:

- [`0001-automatic-mode.md`](docs/adr/0001-automatic-mode.md) — Modo automático y clasificación de tareas.
- [`0002-provider-orchestration.md`](docs/adr/0002-provider-orchestration.md) — Orquestación y selección de proveedores.
- [`0003-provider-adapter-boundary.md`](docs/adr/0003-provider-adapter-boundary.md) — Frontera de adaptadores de proveedores.
- [`0004-execution-audit-ledger.md`](docs/adr/0004-execution-audit-ledger.md) — Bitácora encadenada de auditoría.
- [`0005-scoped-approval-records.md`](docs/adr/0005-scoped-approval-records.md) — Registros de aprobación firmados con alcance.
- [`0006-controlled-local-execution.md`](docs/adr/0006-controlled-local-execution.md) — Ejecución local controlada (`local-run`).
- [`0007-gemini-cli-execution.md`](docs/adr/0007-gemini-cli-execution.md) — Ejecución segura de Gemini CLI (`gemini-run`).
- [`0008-chatgpt-execution.md`](docs/adr/0008-chatgpt-execution.md) — Ejecución HTTPS segura de OpenAI Responses (`chatgpt-run`).
- [`0009-local-llm-backend.md`](docs/adr/0009-local-llm-backend.md) — Inferencia local OpenAI-compatible limitada a loopback (`local-llm-run`).

---

## Decisiones estratégicas y de arquitectura general

### ADR-001: Rama `develob` como integración y protección estricta de `main`

- **Estado:** Aceptada e implementada
- **Contexto:** Un asistente capaz de ejecutar comandos y operar repositorios no debe modificar código estable sin revisión humana previa.
- **Decisión:** Todo el desarrollo se realiza en ramas `feature/*`, `fix/*` o `docs/*` mediante Pull Requests dirigidos exclusivamente a `develob`. La rama `main` permanece protegida; ningún agente ni script puede escribir o fusionar automáticamente en `main`.
- **Consecuencias:** Permite iterar con seguridad y exige evidencia real de pruebas (`unittest`, `check_repository.py`, `skills validate`, `providers validate`) antes de cada fusión.

### ADR-002: Frontera de seguridad obligatoria en adaptadores (`shell=False` + HMAC-SHA-256)

- **Estado:** Aceptada e implementada (PR #6, PR #7 y PR #8)
- **Contexto:** Concatenar cadenas en shells y confiar en banderas simples (`--human-approved`) abre vectores de inyección de comandos y ejecución no autorizada.
- **Decisión:** Toda ejecución local o integración con proveedores vive detrás de la frontera de adaptadores con: catálogo explícito de ejecutables/argumentos, `subprocess.Popen(..., shell=False)`, paso de prompts por `stdin`, entorno sanitizado sin secretos, `timeout`, límites de E/S y verificación de aprobaciones firmadas con **HMAC-SHA-256**.
- **Consecuencias:** Añade una capa ligera de validación previa, pero elimina la inyección de shell y garantiza que toda acción sensible tenga autorización criptográficamente verificable.

### ADR-003: Bitácora encadenada v2 con política de cero fugas

- **Estado:** Aceptada e implementada
- **Contexto:** Se requiere trazabilidad auditable de ejecuciones, tiempos y costos sin convertir los registros en un archivo de secretos o información confidencial.
- **Decisión:** La bitácora v2 encadena eventos mediante hashes y almacena únicamente metadatos sanitizados, duración, códigos de salida y métricas. Queda prohibido persistir prompts completos, respuestas privadas, tokens, variables de entorno o grabaciones de audio. Un fallo al registrar el evento inicial bloquea la ejecución.
- **Consecuencias:** Auditoría verificable e íntegra sin exponer datos sensibles en disco ni en control de versiones.

### ADR-004: Estrategia _Local-First_ y aislamiento `private-context` / `local-only`

- **Estado:** Aceptada e implementada
- **Contexto:** El asistente opera sobre proyectos personales, académicos, datos empresariales confidenciales y métricas privadas.
- **Decisión:** Toda tarea marcada como `private-context` o `local-only` tiene prohibido salir a APIs remotas (`allow_remote=false`) y se procesa exclusivamente en local (`Ollama` / `Jan` en hardware propio a costo $0). Los proveedores remotos se reservan para tareas no confidenciales en modos `balanced`/`quality` bajo límites presupuestarios.
- **Consecuencias:** Máxima privacidad sobre datos sensibles y ahorro sostenido de cuota al delegar exploración y tareas rápidas al modelo local.

### ADR-005: Memoria viva en Markdown + `SQLite + FTS5` (cero dependencias pesadas)

- **Estado:** Aceptada (plantillas en `docs/templates/`; indexador planificado para Fase 2)
- **Contexto:** Las bases vectoriales complejas consumen recursos elevados y dificultan la inspección o edición manual por parte del usuario.
- **Decisión:** La fuente de verdad de cada proyecto son archivos Markdown legibles (`PROJECT_CONTEXT.md`, `DECISIONS.md`, `TASKS.md`, `LESSONS.md`), indexados localmente mediante `SQLite + FTS5` incluido en la librería estándar de Python.
- **Consecuencias:** Búsqueda instantánea 100% offline, cero servicios externos que mantener y memoria completamente auditable por el humano.

### ADR-006: Nodo central en PC y acceso remoto exclusivo por túnel privado (_Fail-Safe_)

- **Estado:** Aceptada (planificada para Fase 3)
- **Contexto:** Abrir puertos en el router o exponer APIs y bases de datos directamente a internet multiplica la superficie de ataque.
- **Decisión:** El cómputo y almacenamiento permanecen en la PC central. El acceso remoto ocurre únicamente mediante API interna sobre **Tailscale o WireGuard** (_zero port-forwarding_). Si el túnel no está activo y autenticado, la API cae automáticamente a `127.0.0.1` (_regla Fail-Safe_), exigiendo además aprobaciones HMAC con TTL corto y _nonce_.
- **Consecuencias:** Permite operar el asistente desde el celular o hardware portátil fuera de casa sin exponer la red doméstica ni la base de datos.

### ADR-007: Voz local y privacidad física (_Push-to-Talk_, sin escucha pasiva 24/7)

- **Estado:** Aceptada (planificada para Fase 3 y Hardware)
- **Contexto:** La escucha continua 24/7 degrada la batería, provoca activaciones accidentales y compromete la privacidad ambiental.
- **Decisión:** Toda interacción de voz se procesa en local con `faster-whisper` (STT) y `Piper TTS` (TTS), activada únicamente mediante botón físico _Push-to-Talk_. Funciones continuas como el modo de expresiones en llamada operan solo bajo demanda sobre base fija (5V), procesando audio exclusivamente en RAM y descartándolo al instante.
- **Consecuencias:** Baja latencia, costo $0 y garantía de que el dispositivo no graba ni escucha sin intención explícita.

### ADR-008: Distribución modular por _extras_ y separación público/privado

- **Estado:** Aceptada (planificada para fases de distribución)
- **Contexto:** Instalar todos los módulos avanzados desde el inicio inflaría dependencias y peso en equipos con recursos acotados.
- **Decisión:** El núcleo permanece ligero en Python y los módulos opcionales se declaran como _extras_ en `pyproject.toml` (`[files]`, `[local,voice,avatar]`, `[web-bots]`, `[all]`). Toda configuración personal, académica o empresarial permanece fuera del repositorio público.
- **Consecuencias:** Base de código limpia, mantenible y apta para publicarse como portafolio profesional al cerrar `v0.1.0`.
