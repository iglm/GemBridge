# Core vs experimental — fork iglm/GemBridge (rama `casa`)

Clasificación tras evaluación externa independiente (2026-12-09). No se borra
lo construido: se ordena por madurez para no vender humo ni inundar al upstream.

## Núcleo serio (candidato a upstream, por piezas)

| Módulo | Qué resuelve | Estado |
|---|---|---|
| `mission_queue` | Cola por tandas, 6 estados, bloqueo codificado, resultado estructurado, reapertura enlazada, JSON atómico con lock portable (fcntl/msvcrt/O_EXCL, sin dependencia nueva; CI Windows lo prueba) | Suite verde; tests de fallos en `tests/test_failure_modes.py` |
| `context_tools` | Selector visual de contexto con presupuesto de tokens, diff/rollback por checkpoint reversible, tarjetas de recuperación de sesión desde snapshots cola/memoria | Nuevo 2026-12-09; suite propia 8 tests; CLI `python -m context_tools` |
| `mission_queue/templates_generic.py` | Plantillas genéricas de desarrollo (refactor, review, bugfix, migración, onboarding, release) sin vocabulario de dominio | Nuevo 2026-12-09; test anti-dominio |
| `memory_bank` | Memoria de proyecto: decisiones con cita, hechos verificados / por verificar, recall, briefs, compactación sin borrar, barrido de secretos | Suite verde; **ya no es PR de memoria genérica**: upstream v0.9.0 trae `memory_store`; se conserva por briefs ligados a tandas y digest trazable (ver `docs/V090-INTEGRACION.md`) |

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
5. PRs que complementen v0.9.0 (checklist de cierre, brief Turn-0, bloqueos, tablero), uno por PR, solo con palabra de Lucas. El PR de `memory_bank` como memoria quedó superado por `memory_store`.
6. Validación con usuarios externos reales antes de declarar v0.9.

## Límites que no cambian

- `main` = espejo limpio de upstream (v0.9.0 integrado 2026-12-09; ver `docs/V090-INTEGRACION.md`). Mejoras en `casa` / `casa/*`.
- Sin pull request sin palabra expresa; nada de inundar al dueño original.
- Gemini solo por interfaz normal y conector emparejado; sin evadir límites.
- Sin secretos, sin datos de clientes, sin caso Luisa en este repo.

## Limpieza quirúrgica 2026-12-09

- Verificado contra el árbol real: ningún módulo casa está vacío
  (mission_queue 18,5 KB, memory_bank 19,8 KB, supervised_swarm 16 KB,
  worker_panel/agent_metrics/parallel_workspaces/assisted_update
  2,8-4,5 KB). La afirmación externa de `__init__.py` vacíos era falsa.
- `fcntl` eliminado como import de módulo: lock portable con fallback.
  SQLite para memoria/cola queda como paso futuro deliberado, no parche.
- Dominio (cursos/podcast/campo/dosis) fuera del núcleo: vive en
  `mission_queue/fabrica_flujos.py` y `ejemplo_*.py`, marcados como
  ejemplos; el registro genérico es `templates_generic.py`.
- Utilidades Tier 1 nuevas en `context_tools`: selector de contexto,
  diff/rollback visual por checkpoint, recuperación de sesión.
