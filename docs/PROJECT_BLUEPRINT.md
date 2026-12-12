# Blueprint Maestro del Proyecto (`ia-personal`)

> **Propósito:** Documento rector de alcance, flujo operativo, trazabilidad viva, metodología de trabajo con IA y glosario técnico de `ia-personal`.
>
> **Regla de aislamiento:** Este documento es 100% genérico y apto para portafolio. Ningún dato privado, credencial, ruta local o información de clientes debe añadirse aquí.

---

## 1. Brief del Proyecto

### Entorno

- **Lenguaje y núcleo:** Python 3.11+ (biblioteca estándar prioritaria; cero frameworks inflados en el núcleo).
- **Control de versiones:** Git con rama estable protegida (`main`) y rama de integración (`develob`). Todo cambio entra por rama dedicada (`feature/*`, `fix/*`, `docs/*`, `test/*`, `refactor/*`, `release/*`) y Pull Request con revisión y fusión manual.
- **Integración continua:** GitHub Actions en Python 3.11, 3.12 y 3.13 (`unittest`, verificador de repositorio, validadores de skills y proveedores).
- **Enfoque operativo:** _Local-first_ con soporte multimodelo (ejecución local, Gemini CLI, API compatible con OpenAI y futuros LLM locales).

### Objetivo

Construir un **AI Workspace modular, auditable y seguro** que coordine múltiples proveedores de IA, agentes y habilidades reutilizables para planear, desarrollar, investigar, documentar y dar seguimiento a proyectos personales, académicos y técnicos, sirviendo además como base metodológica y motor de apoyo para futuros proyectos.

### Datos (Permitidos vs. Prohibidos)

- **Permitidos en repositorio:** Código genérico del motor, políticas declarativas, esquemas de configuración sin secretos, plantillas ficticias (`docs/templates/`), pruebas deterministas con mocks/procesos falsos y documentación técnica.
- **Permitidos solo en almacenamiento local fuera de Git:** Espacios de trabajo reales (`PROJECT_CONTEXT.md`, `TASKS.md`, `LESSONS.md`), índice local `SQLite + FTS5`, claves en variables de entorno o almacén seguro y bitácora operativa local.
- **Prohibidos siempre (en Git y en la bitácora v2):** Prompts privados completos, respuestas privadas completas, contraseñas, API keys, tokens de acceso, datos confidenciales de clientes o grabaciones de audio.

### Límites estrictos

- Prohibido modificar o fusionar directamente sobre `main`.
- Prohibido ejecutar comandos mediante concatenación de texto o `shell=True`.
- Prohibido enviar tareas marcadas como `private-context` o `local-only` a proveedores remotos (`allow_remote=false`).
- Ningún modo de ejecución (`quality` o selección manual) concede permisos por sí solo ni sustituye la aprobación humana firmada (**HMAC-SHA-256**).
- Ninguna aprobación puede sobrepasar el alto duro presupuestario mensual (100%).
- Ningún contenido externo (web, PDF, repositorio de terceros o salida de herramienta) se interpreta automáticamente como instrucción autorizada.

---

## 2. Flujo Operativo de Punta a Punta

Toda tarea que entra a `ia-personal` sigue el mismo ciclo verificable antes de producir efectos reales:

```mermaid
flowchart TD
    A[Solicitud del usuario] --> B[1. Brief y Contexto<br/>Espacio de trabajo + Privacidad]
    B --> C[2. Clasificador Automático<br/>risk + scope + depth + critical]
    C --> D{3. Selección de Modo<br/>0-4: fast | 5-10: balanced | 11+: quality}
    D --> E[4. Motor de Políticas y Plan<br/>Bloqueo en main · Presupuesto · allow_remote]
    E --> F{¿Requiere aprobación<br/>humana?}
    F -->|No| H[6. Revalidación Pre-flight]
    F -->|Sí| G[5. Aprobación Firmada<br/>HMAC-SHA-256 + Alcance exacto + TTL]
    G -->|Válida| H
    G -->|Faltante / Inválida / Caducada| X[Bloqueo + Registro en Bitácora v2]
    H -->|Aprobado| I[7. Registro Inicial Obligatorio<br/>Bitácora Encadenada v2]
    I -->|Fallo al registrar| X
    I -->|OK| J[8. Frontera de Adaptadores<br/>shell=False · stdin · env sanitizado · timeout · límites E/S]
    J --> K[9. Verificación y Rol Tester<br/>Pruebas · Evidencia · Sanitización]
    K --> L[10. Registro Final en Bitácora v2<br/>Hashes · Métricas · Duración · Código de salida]
```

### Reglas del Clasificador y Presupuesto

| Modo           | Puntaje                 | Entrada máx. | Salida máx. | Total máx. | Costo máx. | Rondas | Agentes | Resumen | Caché |
| :------------- | :---------------------- | :----------- | :---------- | :--------- | :--------- | :----- | :------ | :------ | :---- |
| **`fast`**     | `0 – 4`                 | 8,000        | 4,000       | 12,000     | USD 0.25   | 3      | 1       | 65%     | 1 h   |
| **`balanced`** | `5 – 10`                | 24,000       | 8,000       | 32,000     | USD 2.00   | 8      | 3       | 75%     | 4 h   |
| **`quality`**  | `11+` o `critical=true` | 64,000       | 16,000      | 80,000     | USD 10.00  | 15     | 5       | 80%     | 24 h  |

- **Pesos base:** `risk` (`low=0`, `medium=3`, `high=6`, `critical=9`), `scope` (`small=0`, `medium=2`, `large=4`), `depth` (`basic=0`, `standard=2`, `advanced=4`), `critical=true` (`+6` y fuerza `quality`).
- **Presupuesto mensual:** Límite inicial USD 100 · Advertencia y aprobación humana obligatoria al 75% · Alto duro infranqueable al 100%.

---

## 3. Matriz de Trazabilidad Viva

Estado real verificado del repositorio en `develob` frente a la hoja de ruta completa:

| Fase        | Bloque / Rama                                                        | Qué resuelve                                                                                                                          | Estado actual    | Verificación exigida                                                      |
| :---------- | :------------------------------------------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------ | :--------------- | :------------------------------------------------------------------------ |
| **Base**    | Gobernanza, CLI y Modo Automático (PR #1–#3)                         | Clasificador, políticas, bloqueo de `main`, validación de skills y proveedores.                                                       | **Implementado** | `unittest`, `check_repository.py`, `skills/providers validate`            |
| **Base**    | Frontera de Adaptadores, Auditoría v2 y Aprobaciones HMAC (PR #4–#6) | Separación decisión/ejecución, bitácora encadenada sin fugas y firmas HMAC-SHA-256 con TTL.                                           | **Implementado** | Pruebas de firma inválida/caducada, integridad de cadena y alcance exacto |
| **Fase 1**  | `feature/local-execution` (PR #7)                                    | Ejecución local aislada (`local-run`, `builtin_worker`, `shell=False`, `stdin`, `cwd`, entorno sanitizado, `timeout`, cancelación).   | **Implementado** | Pruebas reales y simuladas + verificación en vivo en Windows              |
| **Fase 1**  | `feature/gemini-cli-execution` (PR #8)                               | Adaptador seguro de Gemini CLI (`gemini-run`), corredor compartido `process_execution.py` y detección sin `PATH` abierto.             | **Implementado** | 105 pruebas con proceso falso (`fake Gemini CLI`)                         |
| **Docs**    | Documentación base y plantillas (PR #9–#12)                          | `ARCHITECTURE.md`, `DECISIONS.md` (+ índice `docs/adr/`), `README.md` de portafolio y `docs/templates/`.                              | **Implementado** | `check_repository.py` y revisión manual en `develob`                      |
| **Fase 1**  | `feature/chatgpt-execution`                                          | Adaptador HTTP compatible con OpenAI (`chatgpt-run`), control de presupuesto, reintentos con _backoff_ y sanitización.                | **Implementado** | Pruebas con transporte falso (sin llamadas reales en CI)                  |
| **Fase 1**  | Backend LLM Local (`Ollama` / `Jan`)                                 | Inferencia 100% offline a costo $0 para modo `fast` y tareas `private-context` / `local-only`.                                        | **Planificado**  | Pruebas de aislamiento `allow_remote=false` y latencia local              |
| **Fase 2**  | `feature/execution-orchestrator`                                     | Enrutamiento multiproveedor por roles (`explore` / `implementer` / `planner`), control de rondas y revisión con ojos frescos.         | **Planificado**  | Pruebas de no cambio de proveedor sin aprobación y recálculo de costo     |
| **Fase 2**  | `feature/sanitized-cache` y `feature/context-summaries`              | Caché segmentada por permisos/TTL, memoria `SQLite + FTS5`, `ai resume`, aprobación interactiva HMAC y `ai doctor`.                   | **Planificado**  | Pruebas de invalidación de caché, cero fugas y búsqueda offline           |
| **Fase 2**  | `release/0.1.0`                                                      | Endurecimiento integral y primera promoción controlada hacia `main` tras aprobación humana.                                           | **Planificado**  | Matriz completa Python 3.11–3.13 + auditoría de seguridad                 |
| **Fase 3**  | Nodo Central + Voz Local                                             | API interna FastAPI con regla _Fail-Safe_ (`127.0.0.1`), túnel privado (Tailscale/WireGuard) y voz `faster-whisper` + `Piper TTS`.    | **Planificado**  | Pruebas de _Fail-Safe_, TTL corto + _nonce_ y cero persistencia de audio  |
| **Fase 4+** | Hardware, Distribución y Ecosistema                                  | Empaquetado modular por _extras_ en `pyproject.toml`, organizador `ai organize`, panel local (Tauri) y cliente físico _Push-to-Talk_. | **Planificado**  | Instalación por _extras_ aislados y pruebas de regresión del núcleo       |

---

## 4. Protocolo Estándar de Trabajo con IA (Reutilizable)

Este protocolo aplica tanto al desarrollo de `ia-personal` como a cualquier otro proyecto web, backend, académico o de portafolio que se construya con apoyo de agentes de IA:

### 4.1 Antes de escribir código

1. **Brief primero:** Definir entorno, objetivo, datos sensibles y límites en un archivo `.md` antes de pedir código.
2. **Inspección real:** Verificar rama activa, archivos existentes y pruebas actuales; nunca asumir que algo documentado ya está implementado.
3. **Plan revisado antes de editar:** Exigir a la IA un plan corto que responda explícitamente: _¿cómo validar entradas?_, _¿cómo autenticar/autorizar?_ y _¿cómo probar?_
4. **Verificar, no suponer:** Ante librerías, APIs o flags con duda, pedir nombre exacto, versión y referencia a fuente oficial en lugar de aceptar suposiciones.

### 4.2 Durante la implementación y depuración

1. **Cambios pequeños y enfocados:** Un objetivo claro por rama y por Pull Request, usando _Conventional Commits_.
2. **Depuración estructurada:** Al reportar un fallo, entregar siempre **traza real + resultado esperado vs. resultado obtenido**, y exigir **hipótesis ordenadas por probabilidad** antes de aplicar parches a ciegas.
3. **Cambio de rol (_Tester_ / _Ojos frescos_):** Antes de cerrar un bloque, cambiar el rol del agente a _Tester_ para intentar romper el código (casos borde, entradas inválidas, permisos insuficientes, timeouts) y revisar supuestos ocultos en un contexto limpio.
4. **Filtro de 10 pasos para skills o herramientas externas:** Nunca copiar ni instalar paquetes externos a ciegas; auditar procedencia, licencia, instrucciones completas, permisos, riesgo de secretos, compatibilidad, pruebas, documentación y capacidad de desactivación en un PR independiente.

### 4.3 Checklist de Seguridad y Cumplimiento (Apps Web, APIs y Sistemas)

Aplicar y entregar informe de verificación (_revisadas / hallazgos / arreglados_) antes de publicar cualquier aplicación:

- **Secretos y Git:** Claves API únicamente en servidor (`.env` / gestor de secretos), nunca en código cliente; auditar historial Git y revocar/rotar cualquier clave expuesta.
- **Autenticación y acceso:** Login seguro, contraseñas con _hash_ criptográfico, control de roles en servidor y cierre estricto de rutas administrativas (`/admin`).
- **Datos y consultas:** Validación total en el servidor (incluyendo precios, totales y cantidades negativas), consultas SQL parametrizadas y bloqueo de XSS escapando/sanitizando salidas.
- **Transporte y sesiones:** HTTPS obligatorio, cookies de sesión con `HttpOnly` y atributos seguros, _rate limiting_ en endpoints sensibles, `DEBUG` apagado en producción y auditoría periódica de dependencias.
- **Transparencia y UX ética (en apps orientadas a usuarios):** Política de privacidad y términos claros antes de aceptar, precio total visible antes de pagar, consentimiento sin casillas premarcadas, botón _Rechazar_ equivalente a _Aceptar_ en cookies, eliminación de cuenta/datos, enlace de baja en correos, aviso cuando responde una IA, ausencia de patrones oscuros (_dark patterns_) e inventario de licencias de fuentes e imágenes.

---

## 5. Glosario Técnico

| Término                                  | Definición práctica en este proyecto                                                                                                                                                       |
| :--------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **ADR (_Architecture Decision Record_)** | Documento breve que registra una decisión técnica relevante, su contexto y sus consecuencias para mantener memoria arquitectónica.                                                         |
| **Backoff (Espera progresiva)**          | Estrategia de reintento ante errores temporales de red que incrementa el tiempo de espera entre intentos y detiene la operación al alcanzar un límite máximo.                              |
| **Bitácora encadenada v2**               | Registro de auditoría en el que cada evento incluye el hash criptográfico del anterior para detectar alteraciones, almacenando solo metadatos sanitizados y métricas.                      |
| **Conventional Commits**                 | Convención de mensajes de commit (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`) que mantiene un historial legible y auditable.                                                 |
| **Dark Patterns (Patrones oscuros)**     | Diseños de interfaz engañosos que empujan al usuario a aceptar cobros, suscripciones o cesión de datos sin consentimiento claro.                                                           |
| **Fail-Safe (Fallo seguro)**             | Mecanismo por el cual, si falta una condición de seguridad (por ejemplo, túnel privado inactivo o política desconocida), el sistema cae al estado más restrictivo (`127.0.0.1` o bloqueo). |
| **Harness Engineering**                  | Disciplina de controlar con precisión el contexto, permisos, fronteras de ejecución y pruebas que rodean a un agente de IA para garantizar resultados predecibles y seguros.               |
| **HMAC-SHA-256**                         | Código de autenticación de mensajes basado en hash y clave secreta usado para firmar aprobaciones humanas y verificar que no fueron alteradas ni reutilizadas fuera de alcance.            |
| **Local-first**                          | Principio de diseño donde el cómputo, la memoria y los datos sensibles permanecen prioritariamente en el equipo del usuario, reduciendo dependencia de la nube.                            |
| **Rate Limiting**                        | Límite máximo de peticiones permitidas en una ventana de tiempo para prevenir abuso, fuerza bruta o agotamiento de cuota.                                                                  |
| **`shell=False`**                        | Modo de creación de subprocesos en Python que ejecuta el binario directamente con una lista de argumentos, evitando la interpretación por shell y eliminando la inyección de comandos.     |
| **SQLite + FTS5**                        | Motor relacional embebido en la librería estándar de Python con extensión de búsqueda de texto completo (_Full-Text Search 5_) para indexar Markdown 100% offline.                         |
| **TTL (_Time-To-Live_)**                 | Tiempo máximo de vigencia de una aprobación firmada o una entrada en caché antes de caducar automáticamente.                                                                               |
| **XSS (_Cross-Site Scripting_)**         | Vulnerabilidad que permite inyectar y ejecutar scripts maliciosos en el navegador de otros usuarios cuando no se escapan o sanitizan las entradas.                                         |
