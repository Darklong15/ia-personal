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
python -m ai_workspace.cli memory index --workspace personal --project-dir . --memory-root .ai-workspace/memory
python -m ai_workspace.cli resume --workspace personal --memory-root .ai-workspace/memory
```

Cambia `personal`, el directorio del proyecto y la raíz de memoria si tu
workspace usa otros valores.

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
