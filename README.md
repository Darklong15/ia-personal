# IA Personal

Plataforma modular para coordinar ChatGPT, Gemini CLI y agentes locales con una
política común de ejecución. La primera capacidad del repositorio es el **modo
Automático**, que clasifica cada tarea y selecciona uno de tres modos:

- `fast`: tareas acotadas y de bajo riesgo.
- `balanced`: trabajo cotidiano que necesita más contexto o verificación.
- `quality`: tareas críticas, amplias, avanzadas o de alto riesgo.

La selección no autoriza por sí sola una operación sensible. El motor también
calcula límites de tokens y costo, y puede exigir aprobación humana o detener la
ejecución.

## Inicio rápido

Requiere Python 3.11 o posterior. No hay dependencias de producción.

```bash
python -m pip install -e .
python -m unittest discover -s tests -v
python -m ai_workspace.cli classify \
  --risk high --scope large --depth advanced --critical
```

Resultado esperado para el ejemplo:

```json
{
  "mode": "quality",
  "approval_required": true,
  "execution_allowed": false
}
```

Para confirmar una tarea que requiere intervención humana, se debe repetir la
evaluación con `--human-approved`. La aprobación no permite rebasar un límite
duro de seguridad o presupuesto.

Consulta [la política completa](docs/automatic-mode.md) y
[la decisión de arquitectura](docs/adr/0001-automatic-mode.md).

## Habilidades portables

El catálogo de `.agents/skills/` permite que ChatGPT, Gemini CLI y agentes locales
descubran capacidades con el mismo contrato y carguen instrucciones sólo cuando
son relevantes:

```bash
python -m ai_workspace.cli skills validate
python -m ai_workspace.cli skills list
python -m ai_workspace.cli skills show automatic-mode
```

Consulta [el diseño del registro](docs/skill-registry.md) para crear, validar e
incorporar habilidades de forma segura.

## Proveedores y planificación

El workspace registra ChatGPT, Gemini CLI y agentes locales sin conectarse a
ellos durante la planificación:

```bash
python -m ai_workspace.cli providers validate
python -m ai_workspace.cli providers list
python -m ai_workspace.cli plan \
  --risk medium --scope medium --depth standard \
  --branch feature/mi-cambio
```

Usa `--capability private-context --local-only` para impedir que una tarea salga
del equipo. Consulta [el registro de proveedores](docs/provider-registry.md).

La frontera de adaptadores también puede preparar una simulación sanitizada sin
ejecutar servicios ni mostrar el prompt:

```bash
python -m ai_workspace.cli dry-run \
  --risk low --scope small --depth basic \
  --branch feature/mi-cambio \
  --capability private-context --local-only \
  --task-id ejemplo-001 --prompt-file .ai-workspace/prompt-local.txt
```

Consulta [la guía de adaptadores](docs/provider-adapters.md).

## Medición y auditoría

Las ejecuciones pueden registrar tokens, lecturas de caché, costo, rondas,
proveedor y aprobación en una bitácora local que no admite prompts ni respuestas:

```bash
python -m ai_workspace.cli audit verify
python -m ai_workspace.cli audit summary --month 2026-11
```

Cada evento se enlaza con el anterior mediante SHA-256. Si el archivo cambia, la
verificación falla y se bloquean nuevas incorporaciones. Consulta
[la guía de auditoría](docs/execution-audit.md).

## Aprobaciones verificables

Las simulaciones sensibles exigen un registro firmado que vincula la aprobación
con la tarea, la rama, el proveedor, los permisos y el presupuesto exactos:

```bash
python -m ai_workspace.cli approvals keygen
python -m ai_workspace.cli approvals verify --help
```

La clave y los registros viven localmente en `.ai-workspace/`. Consulta
[la guía de aprobaciones](docs/approval-records.md).

## Ejecución local

El primer flujo operativo usa exclusivamente el adaptador local, programas
permitidos, `stdin`, `shell=False`, entorno mínimo, límites y auditoría:

```bash
python -m ai_workspace.cli local-run \
  --risk low --scope small --depth basic \
  --branch feature/local-execution \
  --task-id local-001 \
  --prompt-file .ai-workspace/local-001.txt
```

Consulta [la guía de ejecución local](docs/local-execution.md). Esta etapa no
habilita conexiones reales con ChatGPT.

## Ejecución con Gemini CLI

El adaptador `gemini-cli` puede ejecutar una instalación compatible mediante una
ruta absoluta conocida, entrada por `stdin`, JSON estructurado, límites y
auditoría. ChatGPT permanece en modo de preparación sin conexión real.

```bash
python -m ai_workspace.cli gemini-run \
  --risk low --scope small --depth basic \
  --branch feature/gemini-cli-execution \
  --task-id gemini-001 \
  --prompt-file .ai-workspace/gemini-001.txt
```

La CLI sólo muestra estado, hashes y métricas sanitizadas; la respuesta privada
no se imprime ni se guarda en la bitácora. Consulta
[la guía de Gemini CLI](docs/gemini-cli-execution.md).

## Flujo de colaboración

El trabajo normal parte de `develob`, usa una rama con propósito y regresa por
pull request:

```bash
git switch develob
git pull --ff-only
git switch -c feature/nombre-corto
```

Los prefijos admitidos son `feature/`, `fix/`, `chore/`, `docs/`, `test/`,
`refactor/`, `release/` y `hotfix/`. Consulta [CONTRIBUTING.md](CONTRIBUTING.md)
para el proceso completo y [el gobierno del repositorio](docs/repository-governance.md)
para las protecciones recomendadas en GitHub.

## Desarrollo seguro

- La rama de integración es `develob`; `main` no recibe cambios directos.
- CI se ejecuta en pushes a `develob` y en PR cuyo destino sea `develob`.
- No se guardan secretos, prompts completos ni contenido externo sin filtrar.
- Los cambios de política requieren pruebas de regresión y revisión humana.
- `python scripts/check_repository.py` valida gobierno, formato y secretos comunes.
