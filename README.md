<p align="center">
  <img src="docs/assets/hero-banner.svg" alt="ia-personal — Local-First, Governed Multi-Model AI Workspace" width="100%">
</p>

<p align="center">
  <img alt="release v0.4.0" src="https://img.shields.io/badge/release-v0.4.0-0F766E?style=flat-square">
  <img alt="Python 3.11, 3.12 and 3.13" src="https://img.shields.io/badge/Python-3.11%20%7C%203.12%20%7C%203.13-2563EB?style=flat-square&logo=python&logoColor=white">
  <img alt="368 tests" src="https://img.shields.io/badge/tests-368-10B981?style=flat-square">
  <img alt="zero external dependencies" src="https://img.shields.io/badge/dependencies-0%20external%20%2F%20stdlib-334155?style=flat-square">
  <img alt="HMAC-SHA-256 fail-closed security" src="https://img.shields.io/badge/security-HMAC--SHA--256%20%C2%B7%20fail--closed-0F766E?style=flat-square">
  <a href="https://github.com/Darklong15/ia-personal/actions/workflows/ci.yml"><img alt="policy-ci status" src="https://github.com/Darklong15/ia-personal/actions/workflows/ci.yml/badge.svg?branch=develob"></a>
</p>

<p align="center">
  <a href="#overview">Overview</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#quickstart">Quickstart</a> ·
  <a href="#commands">Commands</a> ·
  <a href="#security">Security</a> ·
  <a href="#operations">Operations</a> ·
  <a href="#roadmap">Roadmap</a> ·
  <a href="#contributing">Contributing</a>
</p>

<a id="overview"></a>

## Visión general

`ia-personal` es un espacio de trabajo de IA modular en Python 3.11+ para
organizar, investigar, documentar y asistir proyectos sin ceder el control sobre
qué se ejecuta, dónde se ejecuta ni cuánto cuesta. Su diseño **local-first**
separa la decisión de la ejecución real mediante clasificación de riesgo,
políticas verificables, adaptadores aislados y auditoría sanitizada.

No es un chatbot genérico. Es un núcleo gobernado y multiproveedor que conserva
la privacidad de los contextos locales y permite integrar herramientas remotas
únicamente cuando la política y el presupuesto lo autorizan.

> [!IMPORTANT]
> La frontera de ejecución es **fail-closed**: `main` está protegida, toda ruta
> sensible se revalida antes de llegar a un adaptador y las aprobaciones humanas
> requeridas deben estar firmadas con **HMAC-SHA-256**, tener alcance exacto y
> seguir vigentes.

> [!NOTE]
> La bitácora encadenada v2 y la caché sanitizada conservan metadatos operativos,
> no prompts completos, respuestas privadas ni secretos. Los contextos
> `private-context` y `local-only` nunca se envían a proveedores remotos.

### Qué ofrece `v0.3.0`

- CLI unificada para clasificación, planificación, ejecución, diagnóstico,
  resúmenes, memoria, aprobaciones, auditoría y validación.
- Orquestación multiproveedor con fallback explícito, límites duros y caché
  sanitizada opt-in.
- Ejecución local controlada con lista blanca, `shell=False`, `stdin`, entorno
  sanitizado, timeout, cancelación y límites de entrada/salida.
- Memoria local reconstruible desde Markdown mediante SQLite + FTS5.
- Nodo central con API interna Fail-Safe, consultas de contexto de solo lectura
  y aprobaciones HMAC remotas con protección anti-replay.
- Voz local Push-to-Talk en RAM, con Piper por defecto, voz neuronal GPU
  opcional mediante `[voice-gpu]` y Contrato Emocional y Estados Operativos
  v1.0 con 15 emociones y 10 estados independientes.
- Simulador offline de ojos digitales de 240×240 a 60 FPS, con presets,
  accesorios animados y Character Packs 2D locales.
- Chat con Ollama en loopback mediante `chat-live` y `chat-ui`, con rostro,
  voz, micrófono Push-to-Talk, activación de skills, perfil local y memoria
  auditable que se administra desde la sesión.
- `chat-ui` permite cambiar de workspace en caliente y enrutar a distintos
  proveedores según la política del proyecto. Incluye vistas Troko de 240×240
  (Rostro, Pomodoro, Hoy, Hábitos y Recordatorios) y paneles de solo lectura
  Brief, Rescue y Organize.
- Siete Agent Skills portables y Organizador Adaptativo con auditoría,
  detección de perfiles, vista previa, cuarentena y reversión por lote.
- `brief` resume el día y `rescue` prepara un plan para recuperar el foco.
  Ambos consultan el estado local en solo lectura.
- Núcleo construido sólo con la biblioteca estándar de Python: **cero
  dependencias externas obligatorias**; API y voz se instalan mediante extras
  opcionales independientes.

<a id="architecture"></a>

## Arquitectura

<p align="center">
  <img src="docs/assets/architecture-flow.svg" alt="Flujo gobernado desde la CLI hasta los adaptadores, la bitácora y la memoria local" width="100%">
</p>

Cada solicitud atraviesa la misma secuencia: clasificación, verificación de
rama/política/presupuesto, aprobación criptográfica cuando corresponda,
orquestación, adaptador y auditoría. El fallo del registro inicial bloquea la
ejecución.

### Modos de ejecución

El modo `auto` evalúa riesgo, alcance, profundidad y criticidad para seleccionar
uno de los tres modos operativos; elegir un modo manualmente no evita ningún
control de seguridad.

| Modo | Uso recomendado | Prioridad operativa |
| :--- | :-------------- | :------------------ |
| `fast` | Consultas, correcciones y resúmenes breves | Contexto acotado, baja latencia y preferencia local |
| `balanced` | Documentación y tareas técnicas moderadas | Equilibrio entre costo, velocidad y verificación |
| `quality` | Arquitectura, auditorías y cambios críticos | Planeación profunda, controles estrictos y aprobación humana |

### Proveedores validados

| Proveedor | Ruta | Garantía principal |
| :-------- | :--- | :----------------- |
| `local` | Proceso local controlado | Lista blanca, `shell=False`, entorno sanitizado y límites de E/S |
| `local_llm` | Ollama, Jan o servidor compatible en loopback | Sin proxy, redirecciones ni credenciales; costo registrado en `$0.00` |
| `gemini_cli` | Gemini CLI mediante adaptador | Binario y versión validados; prompt enviado por `stdin` |
| `chatgpt` | API HTTPS compatible con OpenAI Responses | Credencial efímera, timeout total, reintentos acotados y aprobación HMAC |

Consulta el diseño completo, las capas y la frontera de seguridad en
[`ARCHITECTURE.md`](ARCHITECTURE.md).

<a id="quickstart"></a>

## Quickstart

Requisitos: **Python 3.11+** y **Git**. Ollama y Gemini CLI son integraciones
opcionales y se instalan por separado sólo cuando se necesitan.

```bash
git clone https://github.com/Darklong15/ia-personal.git
cd ia-personal
git switch develob
python -m venv .venv
```

Activa el entorno virtual:

```powershell
# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1
```

```bash
# Linux / macOS
source .venv/bin/activate
```

Instala el paquete en modo editable, sin resolver dependencias externas, y
comprueba el entorno:

```bash
python -m pip install --no-deps -e .
python -m ai_workspace.cli doctor
python -m ai_workspace.cli doctor --check-live
```

`doctor --check-live` consulta integraciones locales opcionales; usa `doctor`
sin esa bandera para un diagnóstico completamente pasivo.

<a id="commands"></a>

## Comandos principales

Todos los ejemplos usan la entrada pública `python -m ai_workspace.cli`.

### Diagnóstico

```bash
python -m ai_workspace.cli doctor
python -m ai_workspace.cli doctor --check-live
```

### Orquestación con aprobación interactiva y caché sanitizada

Guarda la tarea en un archivo de texto y ejecuta una ruta gobernada:

```bash
python -m ai_workspace.cli orchestrate-run \
  --risk medium \
  --scope small \
  --depth standard \
  --branch develob \
  --task-id docs-review-001 \
  --prompt-file task.txt \
  --interactive-approval \
  --use-cache
```

La aprobación interactiva no sustituye la política: sólo emite una autorización
HMAC efímera después de confirmar el alcance mostrado en terminal.

### Resúmenes y memoria local

```bash
python -m ai_workspace.cli summary save \
  --workspace demo \
  --input summary.md

python -m ai_workspace.cli memory index \
  --workspace demo \
  --project-dir ./notes

python -m ai_workspace.cli memory search \
  --workspace demo \
  --query "next milestone"

python -m ai_workspace.cli resume \
  --workspace demo
```

### Nodo central y voz local

Instala sólo el extra que necesites (`.[api]`, `.[voice]` o `.[api,voice]`).
Valida siempre la API antes de iniciarla y mantén el token fuera de Git:

```bash
python -m ai_workspace.cli api-serve --dry-run
python -m ai_workspace.cli api-serve
python -m ai_workspace.cli voice-status
python -m ai_workspace.cli voice-simulate
```

La API escucha en `127.0.0.1` salvo que se configure una interfaz privada
Tailscale/WireGuard válida. El Push-to-Talk procesa audio y transcripciones sólo
en memoria. Consulta [`docs/operations.md`](docs/operations.md) antes de exponer
el nodo por un túnel privado.

### Chat, rostro y expresión

Con Ollama y el modelo disponibles localmente, inicia la consola web o el chat
de terminal. La voz está desactivada en estos ejemplos.

```bash
python -m ai_workspace.cli chat-ui --host 127.0.0.1 --port 8766 --voice off
python -m ai_workspace.cli chat-live --voice off --no-face
```

Usa el simulador por separado en el puerto 8765 para evitar colisiones. Para
vincularlo a la terminal, sustituye `--no-face` por
`--face-url http://127.0.0.1:8765`.

```bash
python -m ai_workspace.cli face-simulate --host 127.0.0.1 --port 8765
python -m ai_workspace.cli voice-expression --state idle --emotion neutral
```

### Organizador de archivos

Empieza por la auditoría y la vista previa. Usa dos carpetas existentes para
planificar un lote. `--smart` consulta un LLM solo en loopback ($0).
`--clean-project-noise` incluye residuos de proyecto de forma voluntaria.
Revisa el plan antes de aplicar un lote con `--interactive`.

```bash
python -m ai_workspace.cli organize --source ./incoming --audit
python -m ai_workspace.cli organize --source ./incoming --target ./organized --dry-run --smart
python -m ai_workspace.cli organize --source ./project --target ./organized --dry-run --profile project --clean-project-noise
python -m ai_workspace.cli organize --source ./incoming --target ./organized --interactive
python -m ai_workspace.cli organize --undo
```

### Resumen diario y recuperación de foco

```bash
python -m ai_workspace.cli brief
python -m ai_workspace.cli rescue --blocker "Demasiadas tareas abiertas" --minutes 15
```

Los dos comandos admiten `--smart` en loopback. Los paneles de `chat-ui`
permiten consultar estos resultados y las vistas de auditoría y
previsualización de Organize. `chat-ui` nunca mueve ni borra archivos desde
HTTP. Consulta la [guía de operación](docs/operations.md).

### Validación del repositorio

```bash
python -m unittest discover -s tests -v
python scripts/check_repository.py
python -m ai_workspace.cli skills validate
python -m ai_workspace.cli providers validate
```

La suite usa procesos falsos y modos deterministas; no requiere credenciales ni
servicios de pago.

<a id="security"></a>

## Seguridad

La ejecución sensible sigue cinco controles ordenados:

1. **Rama:** rechazo inmediato sobre `main`.
2. **Política:** revalidación de alcance, `allow_remote`, presupuesto y
   aislamiento `private-context` / `local-only`.
3. **Aprobación:** firma HMAC-SHA-256, coincidencia exacta de alcance y TTL.
4. **Adaptador:** argumentos explícitos, `shell=False`, entrada por `stdin`,
   directorio acotado, entorno sanitizado y límites estrictos.
5. **Auditoría:** evento inicial obligatorio y resultado final en una bitácora
   encadenada sin datos confidenciales.

La API de `v0.2.0` añade tokens de dispositivo, rate limiting, kill switch y un
registro SQLite atómico de nonces para impedir la repetición de aprobaciones. El
servidor rechaza `main`, acciones destructivas y cualquier enlace que no sea
loopback o una interfaz privada Tailscale/WireGuard validada.

Las banderas de CLI no pueden reemplazar una aprobación firmada cuando la
frontera exige una. Consulta la política y el modelo de amenazas en
[`SECURITY.md`](SECURITY.md).

<a id="operations"></a>

## Operaciones y documentación

| Documento | Contenido |
| :-------- | :-------- |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | Capas, flujo de seguridad y evolución técnica |
| [`DECISIONS.md`](DECISIONS.md) | Índice de ADRs y decisiones estratégicas |
| [`SECURITY.md`](SECURITY.md) | Política de seguridad, privacidad y manejo de secretos |
| [`docs/operations.md`](docs/operations.md) | Instalación, actualización y recuperación local |
| [`CHANGELOG.md`](CHANGELOG.md) | Historial de versiones |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Flujo Git, commits y requisitos de Pull Request |

Este repositorio público contiene únicamente el motor genérico, políticas,
validadores, pruebas y plantillas. Los archivos `.env`, credenciales, rutas
locales y datos personales, académicos o empresariales deben permanecer fuera
de Git.

<a id="roadmap"></a>

## Roadmap

- **Fase 1 — Adaptadores completos:** cerrada con `local`, `local_llm`,
  `gemini_cli` y `chatgpt`.
- **Fase 2 — Cerebro estable (`v0.1.0`):** cerrada con orquestación por roles,
  aprobación interactiva HMAC, memoria SQLite + FTS5, `resume` y `doctor`.
- **Fase 3 — Nodo central y voz local (`v0.2.0`):** cerrada con API interna
  Fail-Safe en `127.0.0.1` o túnel privado Tailscale/WireGuard, aprobaciones HMAC
  remotas anti-replay y pipeline de voz local Push-to-Talk sin persistencia.
- **Fase 4 — Experiencia local en PC (`v0.3.0`):** completada con voz
  neuronal opcional, contrato emocional, simulador, chat local, catálogo de
  skills y organización reversible de archivos.
- **Fase 4B — Experiencia en PC (`v0.4.0`):** completada con workspaces,
  enrutamiento multi-IA, vistas Troko, Organizador Adaptativo y Brief/Rescue.
- **Siguiente hito (`v0.5.0`):** Character Engine v2 y rediseño de la interfaz.
- **Fases posteriores — Hardware y distribución:** prototipo físico ESP32-S3
  con pantalla y Push-to-Talk, seguido de trabajo de distribución.

<a id="contributing"></a>

## Contributing

El trabajo entra por ramas `feature/*`, `fix/*`, `docs/*`, `chore/*`, `test/*`
o `refactor/*` hacia `develob`. `main` permanece protegida y sólo recibe
promociones de release controladas o hotfixes autorizados.

Antes de proponer cambios, lee [`CONTRIBUTING.md`](CONTRIBUTING.md), ejecuta las
cuatro validaciones y usa **Conventional Commits**. Las decisiones de diseño se
registran en [`DECISIONS.md`](DECISIONS.md); ningún Pull Request se fusiona de
forma automática.
