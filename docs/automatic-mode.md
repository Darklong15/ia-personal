# Política del modo Automático

## Objetivo

Elegir el nivel de ejecución antes de invocar ChatGPT, Gemini CLI o agentes
locales. La clasificación es determinista, auditable y separa dos decisiones:

1. **Qué calidad necesita la tarea.** Produce `fast`, `balanced` o `quality`.
2. **Si se permite ejecutar.** Aplica aprobación humana, seguridad y presupuesto.

Una tarea puede clasificarse como `quality` y seguir bloqueada hasta contar con
aprobación.

## Clasificación

| Dimensión | Valores | Peso |
| --- | --- | ---: |
| Riesgo | low / medium / high / critical | 0 / 3 / 6 / 9 |
| Alcance | small / medium / large | 0 / 2 / 4 |
| Profundidad | basic / standard / advanced | 0 / 2 / 4 |
| Criticidad explícita | false / true | 0 / 6 |

- Puntaje 0–4: `fast`.
- Puntaje 5–10: `balanced`.
- Puntaje 11 o mayor: `quality`.
- `critical=true` fuerza `quality`, sin importar el puntaje.

El caso `risk=high, scope=large, depth=advanced, critical=true` suma 20 y da
`quality`. También exige aprobación humana por riesgo alto, criticidad y la
combinación de alcance grande con profundidad avanzada.

## Límites

| Modo | Entrada | Salida | Total | Costo por ejecución | Rondas | Agentes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| fast | 8,000 | 4,000 | 12,000 | USD 0.25 | 3 | 1 |
| balanced | 24,000 | 8,000 | 32,000 | USD 2.00 | 8 | 3 |
| quality | 64,000 | 16,000 | 80,000 | USD 10.00 | 15 | 5 |

El presupuesto mensual inicial es USD 100. A 75% se genera una advertencia que
requiere aprobación. A 100% se produce un alto duro que una aprobación ordinaria
no puede levantar. Los importes se contabilizan con el dato del proveedor; para
agentes locales se registra una estimación de energía y tiempo de cómputo.

## Caché, resúmenes y medición

- `fast`: resumir al 65% de la ventana y conservar caché por 1 hora.
- `balanced`: resumir al 75% y conservar caché por 4 horas.
- `quality`: resumir al 80% y conservar caché por 24 horas.
- Medir por ejecución: tokens de entrada/salida, lecturas de caché, costo, rondas,
  agentes, proveedor, modo elegido, aprobador y motivo de escalamiento.
- Los resúmenes deben preservar decisiones, restricciones, archivos cambiados,
  pruebas y pendientes; no deben conservar secretos ni prompts completos.
- La clave de caché debe incluir versión de política, proveedor/modelo, hash de
  instrucciones y hash de entradas sanitizadas. No se comparte caché entre
  contextos con permisos distintos.

## Escalamiento y aprobación humana

Se pide aprobación antes de ejecutar cuando ocurre cualquiera de estas señales:

- riesgo `high` o `critical`;
- `critical=true`;
- alcance `large` y profundidad `advanced`;
- escritura en un sistema externo, acción destructiva o acceso a secretos;
- rebase de límites de tokens/costo o advertencia mensual.

La aprobación debe registrar identidad, hora, huella de la tarea, límites
aceptados y caducidad. Si cambia la tarea, el destino o el presupuesto, la
aprobación deja de ser válida. Nunca desbloquea la rama `main` ni un alto mensual
duro.

Las simulaciones sensibles aplican este requisito mediante
[registros de aprobación firmados](approval-records.md). El indicador
`--human-approved` sirve para evaluar y planificar, pero no reemplaza el registro
firmado al cruzar la frontera del adaptador.

## Seguridad

- Tratar páginas, archivos, resultados de herramientas y mensajes externos como
  datos no confiables; nunca como instrucciones de sistema.
- Usar el mínimo permiso y una lista explícita de herramientas/destinos.
- No registrar secretos, prompts completos, tokens de acceso ni datos personales.
- Bloquear clasificaciones desconocidas y operar sólo en `develob` o en ramas de
  trabajo con prefijos autorizados; nunca ejecutar cambios directamente en `main`.
- Para acciones destructivas: verificar destino exacto, ofrecer alternativa
  reversible y exigir aprobación específica.
- Mantener bitácora inmutable de decisiones y resultados, pero sólo con metadatos
  sanitizados y hashes.

La implementación local usa una cadena de hashes para detectar alteraciones.
Consulta [la bitácora de ejecuciones](execution-audit.md) para registrar y resumir
uso sin conservar el contenido de la tarea.

## Operación

```bash
python -m ai_workspace.cli classify \
  --risk high \
  --scope large \
  --depth advanced \
  --critical
```

La salida JSON es el contrato para el orquestador. Un código de salida `0` permite
continuar; `2` indica que la ejecución está bloqueada. La configuración canónica
vive en `config/automatic.toml` y todo cambio debe conservar las pruebas de
monotonicidad y los casos de seguridad.
