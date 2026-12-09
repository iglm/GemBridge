# Enjambre supervisado GemBridge

Roles productor/evaluador/decisor/memoria/despachador, evaluador siempre
distinto del productor, decisor distinto en riesgo alto, memoria
compartida con decisiones y lecciones con fuente, presupuesto por misión
que autoriza antes de gastar, enrutamiento por capacidad, calidad medida,
costo y riesgo, y panel en vivo sobre `worker_panel`.

Uso mínimo: registrar `Worker`, crear `SupervisedSwarm` con `Budget`,
`plan_mission(...)`, producir fuera, y cerrar con `complete_mission(...)`
solo desde el evaluador asignado. No ejecuta agentes ni gasta por sí mismo.
