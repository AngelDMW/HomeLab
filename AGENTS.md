# AGENTS.md — HomeLab (`AngelDMW/HomeLab`)

Guía operativa obligatoria para agentes de IA y **HomeLab Dev Factory** trabajando en este repositorio en modo **CI estricto sin despliegue automático**.

---

## 1. Arquitectura Real

El HomeLab opera en dos nodos Debian 12 + Docker conectados por LAN (`192.168.1.0/24`) y Tailscale. Todo el código y la documentación viven en este único repositorio (`AngelDMW/HomeLab`, desplegado manualmente en `/home/mrdavid/HomeLab` del Nodo 1).

### Nodo 1 — `server` (`192.168.1.3` / Tailscale `100.98.35.64`)
- **Hardware:** Dell OptiPlex 5040 · 4 vCPU · **8 GB RAM** · SSD 228 GB (mantener espacio libre monitoreado).
- **Servicios clave bajo gestión de código:**
  - **HomeLab Nexus** (`docker/nexus`, `:8888`, `homelab-nexus`): PWA FastAPI + SQLite + frontend vanilla JS (`docker/nexus/app/static/`). Centro de mando, bóveda, runbooks y Dev Studio.
  - **HomeLab Sentinel AI** (`docker/sentinel`, `:9090`, `homelab-sentinel`): Gemelo Digital, **16 sondas L7** cada 30 s (incluye Nexus, Corp, Dev Factory, Unbound DNSSEC y CrowdSec) y auto-sanación cognitiva.
- **Otros stacks en Nodo 1:** `docker/pihole` (Pi-hole v6 + Unbound recursivo DNSSEC), `docker/security` (CrowdSec LAPI + bouncer iptables), `docker/media-stack` (Seerr/HomeFlix, Radarr, Sonarr, Bazarr, Prowlarr, FlareSolverr, qBittorrent), `docker/jellyfin` (HomeFlix QSV), `docker/threadfin`, `docker/nextcloud` (+ PostgreSQL), `docker/immich`, `docker/telegram-bot` (Optiplex Brain 3.0), `docker/portainer`.

### Nodo 2 — `homeLab-node2` (`192.168.1.4` / Tailscale `100.67.30.11`)
- **Hardware:** AMD FX-8300 (8 núcleos) · **3.8 GiB RAM** · GPU Radeon RX 550 4 GB · SSD Kingston 223.6 GB (no tocar) + HDD Toshiba 1 TB (`/mnt/storage`).
- **Servicios clave:**
  - **HomeLab Dev Factory** (`docker/dev-factory`, `:8007`, `dev-factory-api`): FastAPI + SQLite; orquesta proyectos (`el-patio`, `dressme`, `homelab`), tickets, sincronización de `ROADMAP.md` y despacho de workflows en GitHub Actions.
  - **HomeLab AI Corp** (`docker/ai-corp`): `homelab-corp-n8n` (`:5678`, 9 workflows) y `corp-tools-api` (`:8006`, herramientas, ledger y autonomía).
  - **Immich ML** (`docker/immich-ml`, `:3003`) y `portainer_agent` (`:9001`).

---

## 2. Límites de RAM (estrictos)

Al modificar cualquier `docker-compose.yml` o servicio, respeta siempre los topes de memoria configurados para no saturar los 8 GB del Nodo 1 ni los 3.8 GiB del Nodo 2:

| Servicio | Nodo | Contenedor | Límite RAM (`mem_limit`) |
| :--- | :---: | :--- | :---: |
| HomeLab Nexus | Nodo 1 | `homelab-nexus` | `192m` |
| HomeLab Sentinel AI | Nodo 1 | `homelab-sentinel` | `512m` |
| HomeLab Dev Factory API | Nodo 2 | `dev-factory-api` | `256m` |
| AI Corp Tools API | Nodo 2 | `corp-tools-api` | `256m` |
| AI Corp n8n | Nodo 2 | `homelab-corp-n8n` | `1024m` |
| Immich Machine Learning | Nodo 2 | `immich-machine-learning` | `2560m` |
| Unbound DNSSEC | Nodo 1 | `unbound` | `128m` |
| CrowdSec | Nodo 1 | `crowdsec` | `256m` |

- No introducir dependencias pesadas ni aumentar `mem_limit` sin justificación explícita en el ticket.
- No tocar los proyectos `el-patio` ni `dressme` desde cambios de este repositorio.

---

## 3. Reglas de Seguridad y Modo CI Estricto

1. **Cero secretos en Git (prohibición total):**
   - **NUNCA** crear, leer, imprimir ni versionar archivos `.env`, `.env.*`, `.sqlite`, `.sqlite3`, `.sqlite-wal`, `.sqlite-shm`, `.pem`, `.key` ni credenciales.
   - **NUNCA** incluir patrones de secretos en código, tests ni documentación (`sk-or-*`, `ghp_*`, `github_pat_*`, bloques `BEGIN ... PRIVATE KEY`).
   - El workflow de CI ejecuta una guardia obligatoria que aborta antes de commit/PR si detecta cualquiera de estos archivos o patrones.
2. **Sin despliegue automático (CI estricto):**
   - El worker de GitHub Actions **NUNCA** intenta conectarse por SSH (`ssh`, `scp`, `rsync`) ni desplegar contenedores en Nodo 1 o Nodo 2.
   - Todo cambio se entrega exclusivamente mediante Pull Request verificado; el despliegue en los nodos es siempre manual tras revisión humana.
3. **Protección de workflows y ramas:**
   - **NUNCA** modificar `.github/workflows/` ni operar directamente sobre `main`.

---

## 4. Comandos de Verificación por Scope

El workflow `.github/workflows/ai-dev-worker.yml` (plantilla `docker/dev-factory/templates/ai-dev-worker-homelab.yml`) valida selectivamente según `verify_scope`:

### `nexus`
```bash
python3 -m py_compile docker/nexus/app/*.py
for f in docker/nexus/app/static/*.js; do node --check "$f"; done
```

### `dev-factory`
```bash
python3 -m py_compile docker/dev-factory/app/*.py
python3 -c "import glob, yaml; [yaml.safe_load(open(p)) for p in sorted(glob.glob('docker/dev-factory/templates/*.yml'))]"
# Si existen tests (test_*.py / *_test.py):
(cd docker/dev-factory && pytest -q)
```

### `sentinel`
```bash
python3 -m py_compile $(find docker/sentinel -maxdepth 3 -name '*.py' | sort)
```

### `compose`
```bash
python3 -c "import glob, yaml; [yaml.safe_load(open(p)) for p in sorted(glob.glob('docker/*/docker-compose.yml'))]"
```

### `all`
Ejecuta secuencialmente las cuatro verificaciones (`nexus` + `dev-factory` + `sentinel` + `compose`) más la guardia obligatoria de seguridad sobre el diff antes de abrir o actualizar el PR.
