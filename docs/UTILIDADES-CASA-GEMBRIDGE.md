# Utilidades casa sobre GemBridge (rama `casa`)

Mejoras revolucionarias y genéricas construidas sobre el fork
`iglm/GemBridge`, sin tocar `main` (espejo limpio del upstream
`mingzi206-gh/GemBridge`; `casa` integrada sobre v0.9.5 el 2026-12-09, ver `docs/V090-INTEGRACION.md`) y sin pull request todavía: el PR al
dueño original será después, cada tanto, solo con mejoras genéricas
maduras, probadas y sin método privado de la casa.

## Ya integradas antes

- `mission_queue`: cola de misiones por tandas, 6 estados, bloqueo
  codificado, resultado estructurado, fábrica de 9 flujos, suite 6/6.
- `memory_bank`: memoria de proyecto por workspace, recall, briefs,
  compactación sin borrar historia, barrido de secretos, suite 11/11
  de módulos junto a mission_queue, cero regresiones contra baseline.

## Nuevas en esta tanda

- `worker_panel`: panel de obreros que agrega cola, memoria, métricas
  y workspaces en dict + Markdown: estados, bloqueos con quién
  desbloquea, ranking de agentes y siguientes acciones.
- `parallel_workspaces`: registro de workspaces paralelos por frente
  (cursos, podcast, código, datos) con aislamiento verificable: rutas
  distintas, sin anidados y sin rutas sensibles conocidas.
- `assisted_update`: actualización asistida que detecta versión nueva,
  verifica licencia, marca áreas vigiladas (OAuth, túnel, checkpoints,
  frontera de rutas), produce plan de prueba aislada y reversión, y
  nunca auto-aplica: adoptar exige palabra del dueño.
- `agent_metrics`: medición comparativa de agentes por calidad, costo,
  velocidad y errores, con puntaje transparente, ranking por tipo de
  tarea y persistencia JSON atómica con bloqueo y barrido de secretos.

## Plantillas

Las plantillas de misión parametrizadas viven en
`mission_queue/fabrica_flujos.py` (9 flujos) y se componen con el panel:
cada tanda nueva nace de plantilla, se mide en `agent_metrics`, deja
memoria en `memory_bank` y se supervisa en `worker_panel`.

## Integración GitHub y pull request futuro

- `main`: espejo upstream, vigilancia de actualizaciones activa.
- `casa`: mejoras de la casa, push con deploy key acotada a este repo.
- Pull request al dueño: después, cada tanto, empaquetando una mejora
  genérica madura (candidata natural: mission_queue + memory_bank +
  worker_panel como sistema de obreros verificables), con pruebas,
  ejemplo mínimo y sin datos ni método privado.

## Enjambre supervisado (`supervised_swarm`)

Roles productor/evaluador/decisor/memoria/despachador, evaluador siempre
distinto del productor, decisor distinto en riesgo alto, memoria
compartida con decisiones y lecciones con fuente, presupuesto por misión
que autoriza antes de gastar (gratuito primero, reserva y liquidación),
enrutamiento por capacidad, calidad medida, costo y riesgo, y panel en
vivo que extiende `worker_panel`. No ejecuta agentes ni gasta por sí
mismo: planifica, autoriza, registra y muestra evidencia.

## Tier 1 genérico (2026-12-09)

- `context_tools.select_context`: selector de contexto con presupuesto
  de tokens, salta binarios, VCS, dependencias y nombres tipo secreto.
- `context_tools` checkpoints: snapshot con manifiesto sha256, diff
  unificado y rollback en un paso que primero fotografía el estado
  actual (el rollback también es reversible).
- `context_tools.build_resume_cards`: tarjetas de recuperación de
  sesión (estados, activas, bloqueos, decisiones) desde snapshots JSON
  de cola/memoria; corrupto o ausente avisa, no explota. HTML listo
  para incrustar en `/ui`, texto breve para abrir sesión del agente.
- `mission_queue.templates_generic`: refactor-with-tests, review-pr,
  fix-bug, migration, onboarding, release-check.
- CLI: `python -m context_tools select|checkpoint|diff|rollback|resume`.


## Integración v0.9.5 (2026-12-09)

Upstream v0.9.5 aporta `memory_store` y `collab_board`; casa no los
duplica. La diferenciación casa es workflow con garantías
(`mission_queue`), briefs/digest por tanda (`memory_bank` redefinido) y
`context_tools`. Detalle y resolución de duplicados:
`docs/V090-INTEGRACION.md`.


## Casos Muse 6/8 aplicados (2026-12-09, sobre v0.9.5)

Entregas revisadas en `iglm/respaldo-muse`
`gembridge-casos-2026-12-09/`: Muse 6 agricultura (12 casos, ack
terminada, revisión en frío APLICAR) y Muse 8 agentes/operación
(12 casos). Muse 7 data science no consta entregado en el repo al
revisar (sin archivo ni ack M7-14); no se inventa su contenido.

Aplicado al núcleo genérico, sin vocabulario de dominio:

- `blocker_inbox` (M8 top-3 #2): vista única de misiones bloqueadas
  ordenada por antigüedad, con dueño, quién desbloquea, qué sí avanza
  y conteo de bloqueos incompletos; dict + Markdown, desde
  `BatchQueue` o snapshot JSON. Complementa `collab_board` sin
  duplicarlo: el tablón es libre, la cola exige bloqueo codificado.
- `context_tools.csv_table` (M6 top-3 #2, generalizado): perfil de
  CSV local sin subirlo y comparación contra rangos citados; rango
  sin fuente se rechaza, columna sin rango queda sin verificar y sin
  recomendación, CSV mal formado falla en voz alta.
- Puerta de cierre (M8 top-3 #1) ya existía y está probada:
  `en-verificacion`/`terminada` exigen diff/tests/risks/next_step.

Lo específico de agricultura (fichas, recetas, dosis) queda como
plantillas/ejemplos de usuario, nunca en el núcleo. PR upstream:
checklist de cierre estructurado para `collab_board(kind="done")`,
pieza quirúrgica separada desde `main` v0.9.5.
