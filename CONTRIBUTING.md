# Contribuir a IA Personal

Todo cambio se desarrolla en una rama corta y se integra mediante pull request.
No se realizan commits directos en `main` ni en `develob`.

## Flujo de ramas

| Rama | Nace desde | Destino del PR | Uso |
| --- | --- | --- | --- |
| `feature/*` | `develob` | `develob` | Capacidades nuevas |
| `fix/*` | `develob` | `develob` | Correcciones |
| `chore/*` | `develob` | `develob` | Mantenimiento y configuración |
| `docs/*` | `develob` | `develob` | Documentación |
| `test/*` | `develob` | `develob` | Cobertura y pruebas |
| `refactor/*` | `develob` | `develob` | Cambios internos sin nueva función |
| `release/*` | `develob` | `develob`, después `develob` a `main` | Preparar versión |
| `hotfix/*` | `main` | `main`, seguido de sincronización a `develob` | Emergencia en producción |

`main` representa versiones estables. Sólo recibe un PR de promoción desde
`develob` o un `hotfix/*`, con aprobación humana y todas las verificaciones en
verde.

## Crear un cambio

```bash
git switch develob
git pull --ff-only
git switch -c feature/nombre-corto
python -m pip install -e .
python -m unittest discover -s tests -v
python scripts/check_repository.py
```

Los nombres deben usar minúsculas y guiones, sin datos personales ni números de
credenciales.

## Commits

Se usa Conventional Commits:

- `feat:` nueva capacidad;
- `fix:` corrección;
- `docs:` documentación;
- `test:` pruebas;
- `refactor:` cambio interno;
- `chore:` mantenimiento;
- `security:` endurecimiento de seguridad.

Cada commit debe ser pequeño, coherente y reversible. No se incluyen secretos,
archivos generados, entornos virtuales ni resultados de ejecución.

## Pull requests

Antes de solicitar revisión:

1. Actualiza la rama con `develob` sin reescribir trabajo ajeno.
2. Ejecuta pruebas y la verificación del repositorio.
3. Completa riesgo, alcance, profundidad, criticidad y modo esperado.
4. Explica efectos de seguridad, costos y compatibilidad.
5. Solicita una revisión del propietario indicado por CODEOWNERS.

No se fusiona un PR con pruebas fallidas, conversaciones sin resolver o cambios
no documentados. Se prefiere **Squash and merge** para conservar un historial
claro.

## Definición de terminado

- El comportamiento solicitado tiene pruebas.
- La documentación refleja la decisión actual.
- La CI pasa en todas las versiones soportadas de Python.
- No hay secretos ni datos sensibles.
- El PR tiene aprobación humana cuando la política lo exige.
- Se actualiza `CHANGELOG.md` si el cambio afecta a usuarios.
