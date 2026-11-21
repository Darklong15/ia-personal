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

## Desarrollo seguro

- La rama de integración es `develob`; `main` no recibe cambios directos.
- CI se ejecuta en pushes a `develob` y en PR cuyo destino sea `develob`.
- No se guardan secretos, prompts completos ni contenido externo sin filtrar.
- Los cambios de política requieren pruebas de regresión y revisión humana.
