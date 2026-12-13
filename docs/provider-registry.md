# Registro de proveedores

El registro describe las capacidades de ChatGPT, Gemini CLI, procesos locales y
servidores LLM locales sin conectarse a ellos. Su configuración canónica vive en
`config/providers.toml` y se carga con `ProviderRegistry`.

## Responsabilidades

- Declarar adaptador, capacidades, modos compatibles y tamaño de contexto.
- Distinguir proveedores remotos de ejecución local.
- Indicar cómo se contabiliza el costo.
- Mantener una prioridad determinista para `fast`, `balanced` y `quality`.
- Filtrar candidatos por capacidad y permiso para usar servicios remotos.

El registro nunca inicia sesión, ejecuta comandos ni transmite contenido. Una
capa posterior convierte sus candidatos en un plan y los adaptadores serán los
únicos componentes autorizados para comunicarse con cada proveedor.

## Planificador

`ExecutionPlanner` combina la política automática con el catálogo. Primero
calcula el modo y las aprobaciones; después filtra proveedores por capacidades,
límite de contexto y permiso para usar servicios remotos. Si no existe un
candidato compatible, produce un alto duro con
`no_provider_matches_requirements`.

El resultado conserva proveedor principal, alternativas, límites y motivos. Es
un contrato de ejecución: no concede permisos adicionales ni llama al proveedor.

## Enrutamiento inicial

| Modo | Prioridad |
| --- | --- |
| `fast` | LLM local, proceso local, Gemini CLI, ChatGPT |
| `balanced` | Gemini CLI, ChatGPT, LLM local, proceso local |
| `quality` | ChatGPT, Gemini CLI, LLM local, proceso local |

La prioridad no ignora capacidades ni seguridad. Una tarea que requiera
`private-context` y prohíba servicios remotos prioriza `local_llm` y conserva el
proveedor `local` como alternativa sólo si también satisface las capacidades. Si
ningún candidato cumple el contrato, la planificación se detiene sin ejecutar.

## Extensión segura

Para añadir un proveedor se debe declarar un adaptador conocido, usar una lista
cerrada de capacidades, añadirlo explícitamente a cada ruta aplicable y cubrir
con pruebas tanto su selección como su rechazo. Las credenciales y rutas locales
no pertenecen a este archivo.
