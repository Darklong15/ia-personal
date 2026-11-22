# Registro de habilidades

IA Personal usa el formato abierto [Agent Skills](https://agentskills.io/) para
compartir capacidades entre clientes compatibles sin acoplarlas a un proveedor.

## Ubicación y estructura

Las habilidades del proyecto viven en `.agents/skills/`, una convención portable
entre clientes. Cada subdirectorio contiene como mínimo `SKILL.md`:

```text
.agents/skills/
├── automatic-mode/
│   └── SKILL.md
└── repository-development/
    ├── SKILL.md
    └── references/
        └── review-checklist.md
```

`SKILL.md` comienza con frontmatter YAML que declara `name` y `description`; el
cuerpo contiene instrucciones. `scripts/`, `references/` y `assets/` son
opcionales y sólo se cargan cuando la habilidad activa los necesita.

## Divulgación progresiva

1. **Descubrimiento:** el registro ofrece sólo nombre, descripción, ubicación y
   compatibilidad.
2. **Activación:** el orquestador solicita una habilidad por nombre y obtiene sus
   instrucciones completas.
3. **Recursos:** el agente abre únicamente las referencias o scripts indicados por
   esas instrucciones.

El registro nunca ejecuta scripts. La autorización de herramientas pertenece al
orquestador y a la política del modo Automático.

## Comandos

```bash
python -m ai_workspace.cli skills validate
python -m ai_workspace.cli skills list
python -m ai_workspace.cli skills show automatic-mode
```

Los comandos devuelven JSON para que ChatGPT, Gemini CLI y agentes locales usen el
mismo contrato. `--root` permite validar otro catálogo compatible.

## Validación

El registro comprueba:

- nombres portables de hasta 64 caracteres y consistencia con el directorio;
- descripción discriminante de hasta 1024 caracteres;
- frontmatter cerrado, campos únicos y metadatos de texto;
- instrucciones no vacías;
- nombres duplicados entre catálogos;
- referencias locales existentes y contenidas dentro de la habilidad;
- advertencia cuando las instrucciones superan 500 líneas.

Los errores bloquean descubrimiento y CI. Las advertencias se reportan sin impedir
la carga para mantener compatibilidad futura.

## Límites de confianza

Una habilidad es contenido ejecutable sólo en sentido operativo: puede sugerir
comandos o herramientas, pero no concede permisos. Antes de incorporar habilidades
externas se revisan procedencia, licencia, scripts, acceso de red, herramientas
solicitadas y posibles instrucciones que intenten ampliar autoridad.

Las habilidades de terceros se importarán mediante PR separado y con versión o
commit de origen registrado. No se descargan ni actualizan automáticamente durante
una ejecución.
