# Operación de una release estable

Esta guía cubre la instalación, actualización y recuperación de `ia-personal`
sin convertir datos derivados en fuentes de verdad ni exponer credenciales.

## Instalación

Se requiere Git y una versión de Python validada por CI (3.11, 3.12 o 3.13).
El núcleo usa únicamente la biblioteca estándar de Python y no declara
dependencias externas.

```bash
git clone https://github.com/Darklong15/ia-personal.git
cd ia-personal
python -m venv .venv
```

Activa el entorno con `.venv\Scripts\Activate.ps1` en PowerShell o con
`source .venv/bin/activate` en Linux y macOS. Después instala el paquete sin
resolver dependencias adicionales:

```bash
python -m pip install --no-deps -e .
python -m ai_workspace.cli doctor
```

Ollama es opcional para `local_llm`: se instala fuera del proyecto, se inicia
por separado y se configura únicamente mediante una URL loopback. Gemini CLI
también es opcional: se instala por separado y su ejecutable debe ser detectable
por el adaptador. Ninguna de estas integraciones es necesaria para usar el
núcleo ni debe añadir credenciales al repositorio.

## Nodo central y voz local

La API y la voz son extras opcionales; el núcleo conserva cero dependencias
externas obligatorias. Instala sólo la capacidad necesaria:

```bash
python -m pip install -e ".[api]"
python -m pip install -e ".[voice]"
python -m pip install -e ".[api,voice]"
```

Antes de iniciar el nodo central, ejecuta la validación sin abrir sockets:

```bash
python -m ai_workspace.cli api-serve --dry-run
python -m ai_workspace.cli api-serve
```

La regla Fail-Safe permite enlazar la API a `127.0.0.1` o a una interfaz
privada verificada de Tailscale/WireGuard. No la enlaces a `0.0.0.0`, una IP LAN
o una IP pública, ni publiques el puerto mediante redirecciones. Si se requiere
acceso remoto, configura primero el túnel privado y repite `api-serve --dry-run`.

El token de dispositivo se conserva en `.ai-workspace/api.token`, con permisos
limitados al usuario del proceso. Ese archivo es local: nunca debe añadirse a
Git, copiarse a la documentación ni mostrarse en salidas compartidas. Ante una
posible exposición, detén la API, rota el token y revoca el anterior antes de
reanudar el servicio. Usa el kill switch para detener nuevas solicitudes durante
una incidencia.

Comprueba el pipeline de voz antes de usar Push-to-Talk:

```bash
python -m ai_workspace.cli voice-status
python -m ai_workspace.cli voice-simulate
```

Audio y transcripciones existen sólo en memoria durante el procesamiento: no
actives volcados, registros crudos ni archivos temporales que los persistan. Los
comandos de voz aceptados por la API se limitan a intents de solo lectura.

## Operación local de v0.6.1

### Voz local con Piper y V14

Instala `[voice-gpu]` en un entorno con GPU compatible y modelos preparados
localmente. Para usar también el micrófono Push-to-Talk, instala `[voice]`,
que incluye `sounddevice` y `faster-whisper`.

```bash
python -m pip install -e ".[voice-gpu]"
python -m ai_workspace.cli voice-status
python -m ai_workspace.cli voice-status --probe-v14
```

Conserva la referencia V14 en almacenamiento local fuera de Git. Configura la
ruta y el SHA-256 esperado de esa copia en la configuración local de voz y
verifícalos antes de seleccionar `--voice v14`. Una referencia ausente o con
hash distinto bloquea la clonación. Audio, transcripciones y procesamiento
DSP se mantienen en RAM. La configuración base usa Piper. Puedes activarlo
en el chat con `chat-ui --voice piper`.

`chat-live`, `chat-ui` y `voice-status` usan `.ai-workspace/voice.local.toml`
si existe y `config/voice.toml` cuando falta. `--voice-config` tiene
prioridad en los tres comandos. `voice-status` también acepta `--config`.
Si el TOML elegido es inválido o inaccesible, el comando informa el error
sin probar el otro archivo. Los dos chats funcionan con modelos de voz
locales y `--dry-run` valida la configuración sin cargar modelos ni abrir
dispositivos. `--voice off` desactiva la síntesis y permite usar el
micrófono Push-to-Talk si sus dependencias y su modelo local están disponibles.

Piper usa `AI_WORKSPACE_PIPER_MODEL` si está definida. Por defecto busca
`piper.onnx` junto a `config/voice.toml` o junto al TOML indicado explícitamente.
En el perfil
`v14_fusion_equilibrada`, apunta `model` al directorio local de Qwen3-TTS Base
en modo `voice_clone`, con los pesos y el subdirectorio `speech_tokenizer`. Las rutas relativas del modelo se resuelven
desde el TOML y las de la referencia desde la raíz del proyecto.

`voice-status` muestra los bloqueos de configuración en `v14.issues`.
`--probe-v14` ejecuta una síntesis corta en RAM con el dispositivo configurado
para comprobar que el modelo arranca y que hay memoria suficiente en ese
momento. Si `v14.probe` devuelve `ok`, puedes iniciar el chat con `--voice v14`.
Con DSP habilitado, V14 protege la última sílaba y añade 250 ms de silencio al
WAV. El lip-sync web toma la amplitud del WAV de Piper o V14 y usa el mismo
reloj de `AudioContext` que la reproducción.

### Simulador, chat y archivos locales

Enlaza `face-simulate` y `chat-ui` estrictamente a `127.0.0.1`. Ambos usan
`8766` por defecto. Para ejecutarlos a la vez, asigna puertos distintos, por
ejemplo `8765` al simulador y `8766` al chat. Mantén ambos servicios fuera de
túneles, proxies inversos y redirecciones de puertos.

```bash
python -m ai_workspace.cli face-simulate --host 127.0.0.1 --port 8765
python -m ai_workspace.cli chat-ui --host 127.0.0.1 --port 8766 --voice off
```

- Crea `.ai-workspace/USER_PROFILE.md` a partir de
  [la plantilla de perfil](templates/USER_PROFILE.md) y mantén esa copia fuera
  de Git. Las notas de chat se guardan en `.ai-workspace/chat_memory.json`;
  consérvalas también fuera de Git y revísalas desde el panel de memoria o
  con `/memory` en `chat-live`. Usa `/forget` para retirar notas en terminal.
- Coloca los Character Packs 2D de confianza en `.ai-workspace/face/packs/`
  o señala un directorio local con `--packs-dir`. Mantén tus packs privados
  fuera de Git y revisa su procedencia antes de cargarlos. Un checkout sin
  packs locales usa cinco packs v2 de `examples/character-packs/`: `anime_violet_v2`,
  `chibi_spark_v2`, `cosmic_star_v2`, `cyber_hud_v2` y `shonen_v2_demo`.
  Ejecuta `python -m ai_workspace.cli face-packs validate` para comprobar el
  inventario y los manifiestos de tu instalación. Avatar Studio permite
  editar capas v2 desde **Apariencia**. Consulta el
  [formato de packs y perfiles](character-packs-v2.md).
- Prepara localmente los modelos de Ollama y, si se usa el micrófono, los
  modelos de transcripción antes de operar offline. Inicia Ollama por separado
  en loopback.

En `chat-ui`, cambia de workspace en caliente desde los workspaces locales
de `.ai-workspace/workspaces/<nombre>`. Los proyectos `private-context` y
`local-only` bloquean destinos externos de forma fail-closed. Los paneles
Brief, Rescue y Organize exponen `/api/brief`, `/api/rescue`,
`/api/organize/audit` y `/api/organize/preview` en loopback y en solo lectura.
Estos paneles de consulta no ejecutan movimientos ni borrados. Las ocho
acciones reales deterministas del chat se proponen mediante tarjetas y no
se ejecutan al enviar un mensaje: requieren confirmación explícita.

### AI Workspace y Modo Programador

La interfaz local tiene tres zonas y siete módulos, con activos web
modularizados, lista blanca de recursos y CSP reforzada. Selecciona uno de
los temas Midnight, Cyber, Graphite o Studio Light y cambia entre los modos
Conversación, Desarrollo y Productividad. Usa los paneles plegables y la
paleta `Ctrl + K` para reducir distracciones. El rostro de 240×240 mantiene
transiciones emocionales continuas con PAD y una trama *halftone* cacheada.

En Desarrollo, consulta el contexto de código y `git diff` del workspace
en solo lectura. Ejecuta pruebas solo en repositorios de confianza y mediante
una acción explícita de la lista blanca; el ejecutor limita el entorno y la
salida. Los fallos se envían al chat únicamente por acción manual.

Revisa el `unified_diff` de cada parche antes de confirmarlo. La aplicación
gobernada bloquea `main`, verifica SHA-256, crea respaldos atómicos y permite
deshacer con verificación de integridad. No sustituyas la confirmación por
una ejecución automática ni publiques los respaldos locales.

### Organización reversible

Empieza con `--audit` para inspeccionar el directorio en solo lectura.
`--profile auto` detecta el perfil entre `inbox`, `media`, `workspace` y
`project`. El organizador protege archivos sensibles sin leer su contenido.
Para incluir residuos del proyecto, activa `--clean-project-noise` con el
perfil `project` y revisa las rutas propuestas en `--dry-run` antes de aplicar.

Ejecuta una vista previa de solo lectura antes de aplicar un lote. Revisa
las rutas y confirma el plan con `--interactive`. Conserva los manifiestos
locales y la cuarentena de duplicados identificados por SHA-256. Para revertir,
indica el identificador del lote en `--undo --batch-id`; la herramienta
verifica los hashes antes de restaurar. Si moviste los manifiestos a un
directorio alternativo, indica el mismo `--manifests-dir` al revertir.

```bash
python -m ai_workspace.cli organize --source ./incoming --audit
python -m ai_workspace.cli organize --source ./incoming --audit --smart
python -m ai_workspace.cli organize --source ./incoming --target ./organized --dry-run
python -m ai_workspace.cli organize --source ./project --target ./organized --dry-run --profile project --clean-project-noise
python -m ai_workspace.cli organize --source ./incoming --target ./organized --interactive
python -m ai_workspace.cli organize --undo --batch-id ID_DEL_LOTE
```

### Resumen diario y recuperación de foco

Ejecuta `brief` para consultar el resumen diario y `rescue` para generar
un plan breve a partir de un bloqueo y del tiempo disponible. Los dos
comandos operan en solo lectura.

```bash
python -m ai_workspace.cli brief
python -m ai_workspace.cli rescue --blocker "Demasiadas tareas abiertas" --minutes 15
```

`--smart` es opcional en `organize`, `brief` y `rescue`. Configura el LLM
local con una URL estrictamente loopback, como `http://127.0.0.1:11434`. La
inferencia tiene coste externo de $0. Si falla o devuelve una respuesta
inválida, se usa el resultado determinista.

## Actualización segura

El directorio `.ai-workspace/` contiene estado local y debe permanecer intacto
entre versiones. Antes de actualizar:

1. Detén ejecuciones activas y crea una copia privada de `.ai-workspace/`.
2. Comprueba que el árbol de trabajo esté limpio con `git status --short`.
3. Actualiza la rama estable solo mediante avance rápido y reinstala el paquete:

   ```bash
   git switch main
   git pull --ff-only
   python -m pip install --no-deps -e .
   python -m ai_workspace.cli doctor
   ```

No uses una limpieza recursiva, un checkout forzado ni copies `.ai-workspace/`
al repositorio. Si `doctor` falla, restaura el código anterior o el tag previo y
conserva la copia del estado local para el diagnóstico.

## Recuperación

### Bitácora v2 alterada

Detén las ejecuciones y conserva una copia de la bitácora como evidencia. Ejecuta:

```bash
python -m ai_workspace.cli audit verify --ledger .ai-workspace/audit.jsonl
python -m ai_workspace.cli doctor --audit-ledger .ai-workspace/audit.jsonl
```

No edites, reencadenes ni anexes eventos a una bitácora inválida. Aísla el
archivo y comienza una bitácora nueva solo después de una revisión humana. Si la
alteración puede implicar exposición, rota también las claves como se indica
abajo.

### Caché corrupta

La caché sanitizada es descartable y nunca es fuente de verdad. Tras detener
procesos activos, inspecciónala y limpia únicamente su directorio:

```bash
python -m ai_workspace.cli cache stats --cache-dir .ai-workspace/cache
python -m ai_workspace.cli cache clear --cache-dir .ai-workspace/cache
```

La siguiente ejecución reconstruirá las entradas necesarias.

### Índice SQLite/FTS5 corrupto

Los Markdown del proyecto son la fuente de verdad. Detén los procesos, conserva
una copia privada de `.ai-workspace/` y aparta únicamente la base SQLite derivada
y sus archivos `-wal` y `-shm`; nunca elimines los Markdown fuente. Reconstruye
el índice indicando el mismo identificador y la raíz de memoria usados antes:

```bash
python -m ai_workspace.cli memory index --workspace personal --project-dir . --memory-root .ai-workspace
python -m ai_workspace.cli resume --workspace personal --memory-root .ai-workspace
```

WorkspaceManager, Brief, Rescue y la CLI usan `.ai-workspace/workspaces` por
defecto. Si el workspace usa otra raíz, pásala con `--memory-root`.
`resume`, Brief y Rescue consultan los resúmenes heredados en
`.ai-workspace/memory/workspaces` cuando el índice principal carece de resumen.
Para buscar o reindexar directamente en ese almacén heredado, usa
`--memory-root .ai-workspace/memory`.

### Rotación de claves HMAC y API

Detén las ejecuciones, aparta la clave HMAC anterior en almacenamiento privado y
genera una nueva sin sobrescribir archivos existentes:

```bash
python -m ai_workspace.cli approvals keygen --key-file .ai-workspace/approval-new.key
```

Las aprobaciones firmadas con la clave anterior deben considerarse revocadas y
emitirse de nuevo para su alcance exacto. Rota las claves API en el panel del
proveedor, actualiza solo las variables de entorno del proceso y revoca las
credenciales anteriores. Nunca escribas claves HMAC, tokens API, prompts ni
respuestas privadas en Git, documentación, bitácoras o salidas compartidas.

## Inicio en un clic (Windows)

Con IA Personal ya instalado en el entorno virtual `.venv`, abre
`scripts/start-ia-personal.cmd` con doble clic. No requiere PowerShell ni
cambiar la política de ejecución. Opcionalmente, ejecuta
`scripts/create_desktop_shortcut.ps1` si tu política permite scripts para
crear el acceso directo **IA Personal** en el Escritorio.

El lanzador abre por defecto una ventana independiente (`--window-mode app`),
sin barra de direcciones ni pestañas, con Edge de preferencia y Chrome/Chromium
como alternativas. Si no encuentra un navegador compatible o no puede iniciarlo,
abre el navegador predeterminado. Usa `--window-mode tab` para abrir una
pestaña normal. `chat-ui` abre una pestaña por defecto y `--no-browser`
evita abrir cualquier ventana.

Por checkout, `launch` y `chat-ui` reutilizan el servidor activo cuando
su identificador en loopback coincide con el registro local de
`.ai-workspace/`. Conservan la URL y la configuración de esa sesión.
Si el registro quedó obsoleto, el siguiente arranque lo reemplaza.

En un arranque nuevo, el lanzador detecta Ollama en el puerto configurado de `127.0.0.1`,
intenta iniciarlo si está disponible y selecciona un modelo instalado.
No descarga modelos ni expone puertos fuera del equipo. Si Ollama no
responde, las vistas locales siguen disponibles. El puerto inicial del
chat es 8766. Si otro servicio lo ocupa, `launch` prueba un puerto vecino
y `chat-ui` informa que el puerto está ocupado.

Usa **Ajustes → Cerrar servidor** o Ctrl+C en la consola para cancelar el
turno o la captura en curso, liberar el puerto y retirar el registro local.
Ollama sigue disponible para otras aplicaciones. Recargar o cerrar una
pestaña deja el servidor abierto, incluido el Companion Dock.

```powershell
python -m ai_workspace.cli launch --dry-run --json
python -m ai_workspace.cli launch --model qwen2.5:7b --voice off
python -m ai_workspace.cli launch --window-mode tab
python -m ai_workspace.cli launch --no-browser --no-auto-ollama
```

La simulación muestra el plan para los argumentos indicados. No consulta
puertos ni servicios, no escribe archivos y no inicia procesos.
