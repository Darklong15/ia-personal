<p align="center">
  <img src="docs/assets/hero-banner.svg" alt="ia-personal — Local-First, Governed Multi-Model AI Workspace" width="100%">
</p>

<p align="center">
  <img src="docs/assets/release-badges.svg" alt="v0.6.0 · Python 3.11 | 3.12 | 3.13 · 508 tests · 0 external / stdlib · HMAC-SHA-256 · fail-closed · MIT" width="590">
</p>

<p align="center">
  <a href="https://github.com/Darklong15/ia-personal/actions/workflows/ci.yml"><img alt="policy-ci" src="https://github.com/Darklong15/ia-personal/actions/workflows/ci.yml/badge.svg?branch=develob"></a>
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

`ia-personal` es un espacio de trabajo de IA **local-first** en Python 3.11+
para organizar archivos, investigar y documentar proyectos. La CLI y la consola
web permiten trabajar con memoria local y varios proveedores. La política del
proyecto y el presupuesto determinan dónde puede ejecutarse cada tarea, con
trazabilidad en una bitácora sanitizada.

> [!IMPORTANT]
> La frontera de ejecución es **fail-closed**: `main` está protegida, toda ruta
> sensible se revalida antes de llegar a un adaptador y las aprobaciones humanas
> requeridas deben estar firmadas con **HMAC-SHA-256**, tener alcance exacto y
> seguir vigentes.

> [!NOTE]
> La bitácora encadenada v2 y la caché sanitizada conservan metadatos operativos,
> no prompts completos, respuestas privadas ni secretos. Los contextos
> `private-context` y `local-only` nunca se envían a proveedores remotos.

### Experiencia en `v0.6.0`

| Capacidad | Qué puedes hacer |
| :-------- | :--------------- |
| **Escritorio y Workspaces** | Iniciar con `launch` en una ventana independiente; cambiar de workspace en caliente y usar enrutamiento multi-IA según la política del proyecto. |
| **Modo Programador** | Consultar contexto de código y `git diff` en solo lectura; ejecutar pruebas permitidas, enviar fallos al chat manualmente y revisar parches con confirmación, respaldo y reversión. |
| **AI Workspace modular** | Trabajar en tres zonas con siete módulos, cuatro temas, modos Conversación, Desarrollo y Productividad, paneles plegables y paleta `Ctrl + K`. |
| **Acciones gobernadas** | Revisar y confirmar ocho acciones deterministas desde el chat; consultar Brief, Rescue y Organize en paneles de solo lectura. |
| **Chat en streaming** | Leer respuestas de Ollama mientras se generan, consultar el estado de la respuesta y cancelar el turno desde el chat web. |
| **Rostro y vistas Troko** | Usar el lienzo local de 240×240 para Rostro, Pomodoro, Hoy, Hábitos y Recordatorios. El rostro suaviza las expresiones con PAD e incorpora respiración, parpadeos y mirada contextual según el estado. |
| **Avatar Studio y capas v2** | Elegir packs locales v1 o v2, personalizar capas v2 en vivo, guardar perfiles con nombre y exportarlos o previsualizar su importación JSON. El Companion Dock muestra el avatar en una ventana independiente. |
| **Lip-sync WAV** | Sincronizar la boca con la amplitud del audio de voz en RAM. En el chat web, el audio y la animación comparten el reloj de `AudioContext`. |
| **Organizador Adaptativo** | Auditar y previsualizar lotes con perfiles detectados automáticamente. La CLI permite incluir residuos de proyecto de forma optativa, confirmar movimientos con cuarentena y revertir un lote. |
| **Brief y Rescue** | Consultar un resumen diario o generar un plan breve para recuperar el foco a partir del estado local, en solo lectura. |
| **Voz en RAM** | Conversar con Push-to-Talk y síntesis local. La configuración de voz base usa Piper. V14 usa el extra opcional `[voice-gpu]` y admite diagnóstico de síntesis con `voice-status --probe-v14`. |
| **API interna Fail-Safe** | Consultar contexto de solo lectura y verificar aprobaciones firmadas con protección contra repetición. La API usa loopback o una interfaz privada validada. |

La CLI también reúne planificación, diagnóstico, aprobaciones, auditoría y
validación. La memoria por workspace se puede reconstruir desde Markdown con
SQLite y FTS5. Siete Agent Skills portables están disponibles en el catálogo.
El núcleo usa la biblioteca estándar de Python. La API y la voz tienen extras
opcionales independientes.

<a id="architecture"></a>

## Arquitectura

<p align="center">
  <img src="docs/assets/architecture-flow.svg" alt="Arquitectura de ia-personal. CLI y consola web, API Fail-Safe, clasificador, controles de seguridad, orquestador, cuatro adaptadores y capacidades locales." width="100%">
</p>

La ejecución gobernada clasifica la solicitud, verifica rama, política y
presupuesto, y exige aprobación firmada cuando corresponde. El orquestador
selecciona el adaptador con fallback explícito, límites estrictos y caché
sanitizada opcional. El fallo del registro inicial bloquea la ejecución.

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

El registro de proveedores 1.1 incluye cuatro adaptadores.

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

Instala sólo los extras que necesites (`.[api]`, `.[voice]` o `.[voice-gpu]`).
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

Para usar V14 en el chat, prepara el modelo y la referencia local verificada en
`.ai-workspace/voice.local.toml`, comprueba la síntesis con
`python -m ai_workspace.cli voice-status --probe-v14` e inicia `chat-ui --voice v14`.

### Inicio de escritorio (Windows)

Con el paquete instalado en `.venv`, abre `scripts/start-ia-personal.cmd`
con doble clic o ejecuta:

```bash
python -m ai_workspace.cli launch --voice off
```

`launch` detecta Ollama en loopback y abre una ventana independiente (modo
`app`) de forma predeterminada. Usa `--window-mode tab` para abrir una pestaña
normal o `--no-browser` para no abrir el navegador. No descarga modelos.
Consulta la [guía de operación](docs/operations.md#inicio-en-un-clic-windows).

### Consola web, chat y vistas Troko

Con Ollama y el modelo disponibles localmente, inicia `chat-ui` y abre
`http://127.0.0.1:8766` en el navegador. El selector de workspaces permite cambiar
de proyecto durante la sesión. El enrutamiento multi-IA aplica la política del
proyecto y bloquea destinos externos para `private-context` y `local-only`.
Los ejemplos inician el chat con la voz desactivada.

```bash
python -m ai_workspace.cli chat-ui --host 127.0.0.1 --port 8766 --voice off
python -m ai_workspace.cli chat-live --voice off --no-face
```

En la consola, alterna entre Rostro, Pomodoro, Hoy, Hábitos y Recordatorios en
el lienzo de 240×240. La sesión también ofrece selectores de modelo, voz y
Agent Skill, micrófono Push-to-Talk y gestión de memoria auditable.
Personaliza la interfaz con los temas Midnight, Cyber, Graphite o Studio
Light; cambia entre los modos Conversación, Desarrollo y Productividad,
pliega paneles y abre la paleta con `Ctrl + K`.

En el modo Desarrollo, revisa el contexto y las diferencias Git del workspace.
Ejecuta pruebas únicamente en repositorios de confianza, mediante la lista
blanca y una acción explícita. Envía manualmente los fallos al chat. Antes de
aplicar un parche, revisa el `unified_diff` y confirma el cambio; se bloquea
`main`, se verifican hashes SHA-256 y se ofrecen respaldos y deshacer.
Las acciones reales del chat también requieren confirmación mediante tarjeta.

Para usar el simulador independiente con `chat-live`,
inícialo en el puerto 8765 y sustituye `--no-face` por
`--face-url http://127.0.0.1:8765`. El simulador admite presets, accesorios y
Character Packs 2D locales. En **Apariencia**, Avatar Studio permite editar
capas v2 y abrir el Companion Dock. Consulta el formato y la compatibilidad de
los [Character Packs](docs/character-packs-v2.md).

```bash
python -m ai_workspace.cli face-simulate --host 127.0.0.1 --port 8765
python -m ai_workspace.cli voice-expression --state idle --emotion neutral
```

### Organizador Adaptativo

Usa carpetas de ejemplo existentes para auditar el origen y previsualizar un
lote. El organizador detecta los perfiles `inbox`, `media`, `workspace` y
`project`. En un proyecto, `--clean-project-noise` incluye residuos de forma
optativa. `--smart` usa un LLM en loopback ($0) con fallback determinista.

```bash
python -m ai_workspace.cli organize --source ./incoming --audit
python -m ai_workspace.cli organize --source ./incoming --target ./organized --dry-run --smart
python -m ai_workspace.cli organize --source ./project --target ./organized \
  --dry-run --profile project --clean-project-noise
```

Tras revisar el plan, confirma el lote de forma interactiva. `--undo` permite
revertir el lote con verificación de integridad.

```bash
python -m ai_workspace.cli organize --source ./incoming --target ./organized --interactive
python -m ai_workspace.cli organize --undo
```

### Resumen diario y recuperación de foco

Usa `brief` para consultar el estado del día y `rescue` para preparar un plan
de recuperación de foco con un bloqueo y un tiempo disponible.

```bash
python -m ai_workspace.cli brief
python -m ai_workspace.cli rescue --blocker "Demasiadas tareas abiertas" --minutes 15
```

Los dos comandos admiten `--smart` en loopback. En `chat-ui`, los paneles
Brief y Rescue muestran sus resultados y Organize ofrece auditoría y vista
previa. Los tres paneles HTTP son de solo lectura. La aplicación y la reversión
de lotes se ejecutan desde la CLI. [Guía de operación](docs/operations.md)

### Validación del repositorio

```bash
python -m unittest discover -s tests -v
python scripts/check_repository.py
python -m ai_workspace.cli skills validate
python -m ai_workspace.cli providers validate
python -m ai_workspace.cli face-packs validate
```

La suite incluye 508 pruebas con procesos falsos y modos deterministas. Puede
ejecutarse sin credenciales ni servicios de pago.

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
- **Fase 5 — AI Workspace y Modo Programador (`v0.5.0`):** completada con
  lanzador de escritorio, acciones gobernadas, herramientas de código,
  interfaz modular y transiciones emocionales PAD.
- **Character Engine v2, Avatar Studio y D5 (`v0.6.0`):** completados con capas
  editables, lip-sync WAV y comportamiento autónomo del avatar.
- **Siguientes pasos** — Pulido menor de voz y Brief, y previsualización y
  exportación RGB565 para la pantalla de 240×240 del ESP32-S3.
- **Fases posteriores — Hardware y distribución:** prototipo físico ESP32-S3
  con pantalla y Push-to-Talk, seguido de trabajo de distribución.

<a id="contributing"></a>

## Contributing

El trabajo entra por ramas `feature/*`, `fix/*`, `docs/*`, `chore/*`, `test/*`
o `refactor/*` hacia `develob`. Los cortes de versión usan ramas `release/*`.
`main` permanece protegida y sólo recibe promociones de release controladas
o hotfixes autorizados.

Antes de proponer cambios, lee [`CONTRIBUTING.md`](CONTRIBUTING.md), ejecuta las
validaciones del repositorio y usa **Conventional Commits**. Registra las
decisiones de diseño en [`DECISIONS.md`](DECISIONS.md). La fusión de Pull
Requests es manual.
