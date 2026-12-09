# Core vs experimental — fork iglm/GemBridge (rama `casa`)

Clasificación tras evaluación externa independiente (2026-12-09). No se borra
lo construido: se ordena por madurez para no vender humo ni inundar al upstream.

## Núcleo serio (candidato a upstream, por piezas)

| Módulo | Qué resuelve | Estado |
|---|---|---|
| `mission_queue` | Cola por tandas, 6 estados, bloqueo codificado, resultado estructurado, reapertura enlazada, JSON atómico con lock | Suite verde; tests de fallos en `tests/test_failure_modes.py` |
| `memory_bank` | Memoria de proyecto: decisiones con cita, hechos verificados / por verificar, recall, briefs, compactación sin borrar, barrido de secretos | Suite verde; **primer PR quirúrgico propuesto** (ver `docs/PR-MEMORY-BANK-DRAFT.md`, no enviado) |

Regla del núcleo: quien produce no se aprueba (`en-curso → en-verificacion →
terminada` es obligatorio y está probado), toda reescritura exige suite completa
inmediata, y ningún secreto entra a JSON/memoria (barrido al escribir).

## Experimental (uso interno, no proponer upstream todavía)

| Módulo | Por qué experimental |
|---|---|
| `supervised_swarm` | Enjambre sobre Gemini Web: latencia y rate-limit por salto; útil interno con presupuesto, frágil como producto |
| `parallel_workspaces` | Paralelismo multiplica conflictos hasta probar recuperación ante caída de sesión |
| `worker_panel` | Vista útil, pero sin memoria/cola maduras olvida entre sesiones |
| `agent_metrics` | Calidad/costo sobre web son estimaciones; migrar a telemetría real (latencia MCP, errores de transporte, tamaño de contexto) |
| `assisted_update` | Toca el gateway vivo; exige ventana de mantenimiento con humano presente |

## Qué falta para ser serio/famoso (orden)

1. Tests de fallos reales (locks huérfanos, JSON corrupto, secretos con formato
   raro, caída a mitad de tanda) — iniciado en `test_failure_modes.py`.
2. CI propio de la rama casa (`.github/workflows/casa-ci.yml`).
3. Doctor de 3 segundos (`scripts/doctor_casa.py`) e instalador de un comando
   (`install.sh`).
4. README con 3 casos concretos, sin jerga interna.
5. PR quirúrgico de `memory_bank` al dueño, cada tanto, solo con palabra de Lucas.
6. Validación con usuarios externos reales antes de declarar v0.9.

## Límites que no cambian

- `main` = espejo limpio de upstream v0.8.0. Mejoras en `casa` / `casa/*`.
- Sin pull request sin palabra expresa; nada de inundar al dueño original.
- Gemini solo por interfaz normal y conector emparejado; sin evadir límites.
- Sin secretos, sin datos de clientes, sin caso Luisa en este repo.
