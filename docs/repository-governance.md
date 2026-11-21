# Gobierno del repositorio

## Modelo de ramas

```mermaid
flowchart LR
    W[feature / fix / chore / docs / test / refactor] -->|PR + CI + revisión| D[develob]
    D -->|PR de versión + aprobación| M[main estable]
    H[hotfix] -->|PR urgente + aprobación| M
    H -->|sincronizar corrección| D
```

- `develob` es la rama predeterminada para trabajo e integración.
- `main` contiene únicamente estados estables y nunca recibe pushes directos.
- Cada cambio normal vive en una rama corta y llega a `develob` mediante PR.
- La promoción de `develob` a `main` es una decisión humana de versión, no una
  automatización implícita.

## Controles incluidos en el repositorio

- CODEOWNERS asigna la revisión al propietario.
- La CI prueba Python 3.11, 3.12 y 3.13.
- `branch-policy` rechaza combinaciones de origen/destino no autorizadas.
- Dependabot propone actualizaciones hacia `develob`.
- Los formularios de issues capturan riesgo, alcance y profundidad.
- `scripts/check_repository.py` revisa archivos obligatorios, codificación,
  espacios, política de ramas y patrones comunes de secretos.

## Configuración recomendada en GitHub

Estas opciones se aplican en **Settings > Branches > Add branch protection
rule**. Los archivos del repositorio no pueden activarlas por sí solos.

### Regla para `develob`

- Requerir pull request antes de fusionar.
- Requerir al menos 1 aprobación y revisión de CODEOWNERS.
- Descartar aprobaciones obsoletas cuando cambie el código.
- Requerir conversaciones resueltas.
- Requerir `branch-policy` y todos los trabajos `policy-ci`.
- Bloquear force pushes y eliminación de la rama.

### Regla para `main`

- Aplicar todos los controles de `develob`.
- Restringir el origen a `develob` o `hotfix/*` mediante `branch-policy`.
- Restringir quién puede hacer push y no permitir excepciones administrativas.
- Requerir aprobación humana para cada promoción.

### Repositorio

- Establecer `develob` como rama predeterminada para que los PR nuevos apunten al
  destino correcto.
- Activar **Automatically delete head branches** después de fusionar.
- Permitir **Squash merging** y desactivar merge commits si se desea un historial
  lineal.
- Activar Dependabot alerts, secret scanning y push protection cuando estén
  disponibles para la cuenta.

## Versiones

Las versiones usan SemVer. Una rama `release/x.y.z` prepara notas, pruebas y
compatibilidad en `develob`. Después se abre un PR `develob -> main`; al aprobarlo
se crea la etiqueta `vx.y.z` y la publicación correspondiente. Nunca se etiqueta
un commit que no esté en `main`.
