# ADR 0009: Backend LLM local limitado a loopback

- **Estado:** Aceptado
- **Fecha:** 2026-12-12

## Contexto

Las tareas `fast`, `private-context` y `local-only` necesitan inferencia útil sin
enviar contenido fuera del equipo ni consumir cuota de proveedores remotos.
Ollama, Jan y otros servidores locales ofrecen una superficie compatible con
`POST /v1/chat/completions`, pero una URL configurable sin restricciones podría
convertir el supuesto backend local en una salida de datos a internet o a la
red LAN.

## Decisión

Se incorpora el proveedor `local_llm` y el adaptador `local-llm` usando sólo la
biblioteca estándar. La configuración admite modelo y puerto, pero limita el
host a `127.0.0.1`, `localhost` o `::1`; fija la ruta de chat, omite credenciales,
no hereda proxies y no sigue redirecciones.

La frontera fuerza `allow_remote=false`, acepta `private-context` y
`local-only`, bloquea `main`, comprueba la rama declarada, revalida el plan y
exige una aprobación HMAC-SHA-256 firmada cuando la política lo indique. Cada
llamada tiene límites de bytes, tokens, timeout, plazo total, cancelación y
reintentos acotados. La bitácora v2 registra sólo metadatos sanitizados, tokens,
latencia y costo local `$0.00`.

El adaptador de procesos `local-run` conserva selección explícita del proveedor
`local`, mientras que el planificador prioriza `local_llm` para tareas privadas
y modo `fast`. No se habilita aún un orquestador multiproveedor.

## Consecuencias

- El contenido privado permanece en loopback y no depende de credenciales ni
  servicios de pago.
- Ollama usa normalmente el puerto `11434`; Jan puede configurarse en `1337`.
- Servidores enlazados a una IP LAN o que requieran autenticación no son
  compatibles con esta versión deliberadamente restrictiva.
- Las respuestas completas son transitorias: sólo hashes, tamaños y métricas
  sanitizadas llegan a la CLI y a la auditoría.
- La Fase 1 de adaptadores queda completa; el enrutamiento multiproveedor por
  roles permanece reservado para la Fase 2.
