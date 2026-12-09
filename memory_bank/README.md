# `memory_bank`

Memoria de proyecto por workspace en Python estándar, diseñada para trabajar junto con `mission_queue` y evitar repetir errores entre sesiones.

## Características principales

- **Persistencia JSON atómica + bloqueo simple:** escritura en archivo temporal con `os.replace` y bloqueo exclusivo mediante `file_lock` (`fcntl.flock`).
- **Esquema de entradas tipado y validado (`EntryKind`):**
  - `decision`: exige `source_or_citation` (cita o fundamento).
  - `verified_fact`: exige `source_or_citation` (fuente).
  - `unverified_fact`: marca explícitamente el estado `por-verificar`.
  - `convention`: regla o convención operativa del workspace.
  - `blocker`: exige `unblocked_by` y `advances_while_blocked`.
  - `delivery`: exige `evidence`.
- **Búsqueda y recall de últimas decisiones:** `search(...)` por texto, tipo, tanda o misión, y `recall_recent_decisions(...)`.
- **Resúmenes de apertura y cierre de sesión:** `opening_brief(...)` y `closing_brief(...)`.
- **Integración con `mission_queue`:** `link_mission_result(...)` enlaza misión, tanda, bloqueo y resultado estructurado (`diff`, `tests`, `risks`, `next_step`).
- **Compactación por tandas sin borrar historia:** `compact_batch(...)` marca entradas compactadas con `compacted_into` y registra un `digest` trazable en `entries` y `compactions`, preservando el historial completo.
- **Barrido de secretos al escribir:** `scan_for_secrets(...)` / `assert_no_secrets(...)` bloquean tokens, claves API, cabeceras `Bearer`, bloques `PRIVATE KEY` y asignaciones de credenciales antes de guardar o registrar entradas.

## Ejemplo incluido

`memory_bank/ejemplo_flujos.py` muestra un escenario completo sin datos sensibles con:
- Cosecha por libro (`tanda-cosecha-libro-01`)
- Podcast (`tanda-podcast-spotify-01`)
- Curso Hotmart (`tanda-curso-hotmart-30-01`)
- Dosis húmica (`tanda-dosis-humica-01`): fórmula patrón de **280 g de leonardita + 90 g de KOH**, drench de **3 cc por litro**, candidata de **60 g de KOH por verificar**, manteniendo **280 g de leonardita en ambos escenarios**.

## Pruebas

```bash
python3 -m unittest discover -s tests -v
```
