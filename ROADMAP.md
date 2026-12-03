# HomeLab Roadmap (`AngelDMW/HomeLab`)

Backlog sincronizado con **HomeLab Dev Factory** en modo **supervisado** y **CI estricto** (sin despliegue automático a Nodo 1/2).

## Formato de Tareas

Añade tareas pendientes en la sección **Pendientes** usando uno de los scopes válidos (`nexus`, `dev-factory`, `sentinel`, `compose` o `all`):

- Formato: ``- [ ] [nexus|dev-factory|sentinel|compose] Título corto y claro de la tarea``
- Detalles opcionales: sangra 2 espacios debajo de la tarea para incluir especificación, archivos objetivo y criterios de aceptación.
- Ejemplos de sintaxis:
  - ``- [ ] [nexus] Mejorar filtros de estado en el panel Dev Studio``
  - ``- [ ] [dev-factory] Añadir tests unitarios para parser de roadmap``
  - ``- [ ] [sentinel] Refinar formato de reporte de auditoría``
  - ``- [ ] [compose] Ajustar etiquetas o healthcheck en servicio específico``
- Regla obligatoria: nunca solicitar ni commitear archivos `.env`, `.sqlite*`, `.pem` ni credenciales; ningún ticket realiza despliegues por SSH.

---

## Pendientes

_(Sin tareas pendientes en cola. Añade ítems `- [ ] [scope] ...` aquí y ejecuta Sync Roadmap desde HomeLab Nexus.)_

---

## Completadas

- [x] [sentinel] v1.9.2: Supervisión real de Nodo 3 (`homelab-node3` · Oracle Cloud ARM64 · `100.90.122.124`, `portainer_agent` `:9001`), exposición estructurada de `node1`/`node2`/`node3` en `/api/state` y `/api/twin` (`0` anomalías)
- [x] [dev-factory] Integrar `AngelDMW/HomeLab` a HomeLab Dev Factory en modo CI estricto (plantilla `ai-dev-worker-homelab.yml`, `AGENTS.md` y `ROADMAP.md`)
- [x] [all] Blindar `ai-dev-worker.yml` (preservar `.env.example`), añadir radar de red (`/api/node/network`), control `start/stop/restart` y `docker/prune` en Sentinel/AI Corp, y logs CI de solo lectura en `dev-factory-api`
