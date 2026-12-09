# Integración upstream v0.9.0 en rama `casa` (2026-12-09)

Orden de Lucas: primero actualizar el fork a upstream v0.9.0, `main`
espejo y `casa` integrada sobre v0.9.0, resolver duplicados y verificar
tests/CI, antes de utilidades nuevas o pull request.

## Estado

- `main` sincronizado por fast-forward con `mingzi206-gh/GemBridge`
  (merge-upstream): incluye release v0.9.0 (`18b33f0`) y el commit de
  documentación posterior del upstream. Espejo limpio, sin cambios casa.
- `casa` integrada con merge de `main`: el único conflicto fue
  `README.md` (sección casa al final vs aviso de no afiliación del
  upstream); resuelto conservando ambos textos y actualizando la
  sección casa a v0.9.0. El resto entró limpio: casa no tocaba el
  gateway, upstream no tocaba los paquetes casa.
- Sin pull request al upstream. Sin cerrar túnel. Sin secretos.

## Qué trae v0.9.0 y qué no se duplica

| Upstream v0.9.0 | Casa | Resolución |
|---|---|---|
| `gateway/memory_store.py`: memoria persistente SQLite WAL + FTS5, BM25, trust tiers human/agent, rechazo de secretos, Turn-0 pinned rules, auto-yield ante memoria externa | `memory_bank`: entradas tipadas, briefs, compactación con digest, barrido de secretos | **No duplicar memoria genérica.** `memory_bank` deja de ser candidato a PR como memoria; se conserva solo por lo que `memory_store` no hace: briefs ligados a tandas/misiones y compactación no destructiva con digest trazable. Migración futura a evaluar: briefs/digest sobre `memory_store`. |
| `gateway/collab_store.py` (`collab_board`): blackboard append-only handoff/finding/question/claim/done, leases asesores de archivos, flight recorder `activity_trail` 200 filas/72 h, beacons en `initialize.instructions` | `mission_queue`: 6 estados con transiciones válidas, bloqueo con `unblocked_by` + `advances_while_blocked`, resultado estructurado obligatorio, reapertura enlazada | **Complementarios, no duplicados.** El board es libre y asesor; la cola impone garantías de workflow. Esa es la diferenciación casa que sobrevive a v0.9.0. |
| `/ui` pestaña Memory & Board, aliases OAuth por cliente | `worker_panel`: panel dict/Markdown de cola/memoria/métricas | Panel casa queda experimental; la vista oficial es la del upstream. Un tablero de tandas futuro debe montarse sobre `/ui` v0.9.0, no competir con él. |
| `activity_trail` (metadata cruda) | `agent_metrics`: calidad/costo por agente | Métricas casa siguen experimentales (estimaciones); si se retoman, deben alimentarse del trail real, no de cifras sintéticas. |
| Hub async 40 s, `roots/list`, hardening | `context_tools`: selector de contexto, diff/rollback, resume cards | Sin solape: context_tools sigue núcleo casa. |
| — | `supervised_swarm`, `parallel_workspaces`, `assisted_update` | Experimentales internos, sin cambio. |

## Consecuencias para PR futuros

- El borrador `docs/PR-MEMORY-BANK-DRAFT.md` queda **superado** por
  `memory_store`: no enviarlo como memoria genérica.
- Candidatos PR que sí complementan v0.9.0, en orden: checklist de
  cierre obligatorio, brief Turn-0 de workflow compuesto con los
  beacons, inbox de bloqueos, tablero de tandas en `/ui`, plantillas
  como archivos, digest automático por tanda. Uno por PR, con tests,
  solo con palabra expresa de Lucas.
- Utilidades nuevas se construyen **después** de esta integración
  verificada, ya sobre la base v0.9.0 (cableado MCP/REST/UI del gateway
  vigente, no del v0.8.0).
