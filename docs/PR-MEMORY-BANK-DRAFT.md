# PR draft SUPERADO por upstream v0.9.0 (NO ENVIADO, NO ENVIAR como memoria genérica)

> Upstream v0.9.0 ya trae `memory_store` (SQLite+FTS5, trust tiers).
> Este borrador queda como registro histórico; ver `docs/V090-INTEGRACION.md`.

> Estado: preparado, **no enviado**. Se envía solo con palabra expresa de
> Lucas, cada tanto, sin inundar al dueño original. Este archivo es el texto
> listo para pegar cuando se decida.

## Título propuesto

`feat: add optional project memory bank with secret scrubbing`

## Cuerpo propuesto (para mingzi206-gh/GemBridge)

Gemini Web sessions lose project state between chats. This PR adds an
optional, self-contained `memory_bank` module that a workspace can use to
persist verified project memory locally:

- Typed entries: decision (requires citation), verified fact (requires
  source), unverified fact (marked as such), convention, blocker (requires
  who unblocks + what advances meanwhile), delivery (requires evidence).
- Session briefs: `opening_brief()` / `closing_brief()` for continuity.
- Non-destructive compaction: deliveries are digested, history is never
  deleted, digest keeps traceability (`compacted_into`).
- Secret scrubbing on write: tokens, Bearer headers, API keys and private
  keys are rejected before anything is persisted.
- Atomic JSON persistence with a simple file lock; no new dependencies,
  no shell, no changes to the standard profile or the gateway.

Tests: `tests/test_memory_bank.py` (schema, recall, briefs, compaction,
secret rejection, concurrency, integration) plus failure-mode tests.
No existing files modified except docs; `main` behavior unchanged.

## Alcance exacto del PR (quirúrgico)

- `memory_bank/__init__.py`, `memory_bank/README.md`
- `tests/test_memory_bank.py` (+ casos de `tests/test_failure_modes.py`
  que tocan memory_bank)
- Nada de mission_queue, swarm, panel ni métricas en este PR.

## Antes de enviar (checklist)

- [ ] Palabra expresa de Lucas.
- [ ] Rebase sobre upstream vigente y suite completa verde en CI.
- [ ] Ejemplo mínimo reproducible en el cuerpo (20 turnos, ahorro de contexto).
- [ ] Confirmar que no viaja método privado ni datos de la casa.
