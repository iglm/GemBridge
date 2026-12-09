# Cola de Misiones por Tandas y Fábrica de Flujos (`mission_queue`)

Fábrica de tandas y misiones parametrizadas para `iglm/GemBridge` con verificación mecánica para supervisión, bloqueo codificado, reapertura enlazada y persistencia JSON con bloqueo simple de concurrencia.

## Estados de misión
1. `en-preparacion`
2. `lista`
3. `en-curso`
4. `bloqueada` (exige `reason`, `unblocked_by` y `advances_while_blocked`)
5. `en-verificacion` (exige `diff`, `tests`, `risks` y `next_step`)
6. `terminada`

## Reapertura desde `terminada`
`queue.reopen_completed_mission(...)` deja intacta la misión `terminada` y crea una nueva misión enlazada (`reopened_from=<id_terminada>`), registrando el enlace en el historial de ambas.

## Persistencia con bloqueo de concurrencia simple
`save_json` y `load_json` usan `file_lock` (`fcntl.flock` sobre archivo `.lock` adyacente) y escritura atómica vía archivo temporal + `os.replace`.

## Flujos incluidos en `mission_queue/fabrica_flujos.py`
* Cosecha máxima por libro (incluye ejemplo de reapertura enlazada `LIB-01` -> `LIB-01-REV1`)
* Podcast Spotify
* Curso Hotmart US$30
* Ficha de campo cafetera
* Inventario sin duplicados
* Detector de afirmaciones sin fuente
* Calculadora de dosis húmica (`candidate_koh_g`: patrón `280 g` leonardita + `90 g` KOH, drench `3 cc por litro` / `3 cc/L`, candidata `60 g` KOH por verificar; la leonardita sigue en `280 g` en ambos escenarios)
* Evaluación de agentes
* Tablero de obreros

## Ejecución rápida
```bash
python3 -m mission_queue.fabrica_flujos
python3 -m unittest discover -s tests -v
```
