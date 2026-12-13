# Contexto del Proyecto (`PROJECT_CONTEXT.md`)

> Plantilla genérica de espacio de trabajo para `ia-personal`. Copiar fuera del repositorio público al iniciar un proyecto real.

## Metadatos del espacio de trabajo

- **Proyecto:** `<nombre-del-proyecto>`
- **Espacio de trabajo:** `<personal | academic | business>`
- **Nivel de privacidad:** `<public | internal | private-context | local-only>`
- **Permitir proveedores remotos (`allow_remote`):** `<true | false>`
- **Repositorio / Ruta local:** `<ruta-o-url-fuera-de-git>`
- **Última actualización:** `YYYY-MM-DD`

---

## 1. Objetivo y alcance

Describe en 2 o 3 líneas qué problema resuelve este proyecto y qué queda explícitamente fuera de alcance en la etapa actual.

- **Objetivo principal:** `<descripción breve>`
- **Fuera de alcance por ahora:** `<elementos excluidos>`

---

## 2. Stack y entorno técnico

- **Lenguajes / Frameworks:** `<ej. Python 3.11+, FastAPI>`
- **Base de datos / Almacenamiento:** `<ej. SQLite + FTS5>`
- **Servicios / Infraestructura:** `<ej. local-only, Dokploy, Vercel>`
- **Comandos clave de validación:**
  ```bash
  # Reemplazar por las pruebas del proyecto
  python -m unittest discover -s tests -v
  ```

---

## 3. Reglas y restricciones del proyecto

- **Privacidad y secretos:** Nunca versionar archivos `.env`, credenciales ni datos confidenciales.
- **Flujo de cambios:** `<ej. ramas feature/* hacia develob; main protegida>`
- **Presupuesto / Modo preferido:** `<fast | balanced | quality | auto>`

---

## 4. Estado actual y punto de reanudación (`ai resume`)

- **Último hito completado:** `<descripción breve>`
- **En progreso:** `<tarea o rama activa>`
- **Bloqueos conocidos:** `<ninguno o detalle>`
- **Siguiente acción concreta:** `<primer paso al retomar>`
