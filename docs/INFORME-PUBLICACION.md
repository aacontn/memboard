# Informe de preparación para publicación Open Source

Este documento resume los cambios realizados en la rama `publico` para liberar Memboard como código abierto (MIT), detalla qué elementos permanecen en español y por qué, identifica los puntos sensibles en Linux y Windows, y lista las decisiones pendientes antes de etiquetar `v0.1.0`.

---

## 1. Qué cambió

- **Traducción completa al inglés del código, formato, CLI, MCP e interfaz web**:
  - Módulos de `memboard/` renombrados y traducidos al inglés (`layout`, `page`, `paths`, `config`, `redact`, `facts`, `graph`, `health`, `guard`, `proposals`, `gate`, `instructions`, `plug`, `sources`, `folder_sync`, `sync`, `install`, `context`, `search`, `index`, `when`, `provenance`, `profile`, `origins`, `improvements`, `shorten`, `start`, `extensions`, `load`, `export`, `review`, `sessions`, `handoff`, `hook`, `capture`, `connector`, `view`, `serve`, `commands`, `extra_commands`).
  - Claves y cabeceras canónicas en inglés (`summary`, `updated`, `authors`, `locations`, `aliases`, `superseded-by`, `## Always read`, `## Other`, `## Before`, `- Until YYYY-MM-DD:`, `(expires YYYY-MM-DD)`, `(said on YYYY-MM-DD)`), plantilla en `memboard/template/`, herramienta MCP y vista web (`memboard/view.html` y `memboard/views/`).
  - Benchmarks y utilidades traducidos en `benchmarks/` y `scripts/clean-agent-test`, con suite de pruebas completa en `tests/` (`621` pruebas en verde en macOS con Python 3.9, frente a las `612` de `base`).
- **Compatibilidad sin migración con memorias existentes en español**:
  - `layout.py`, `page.py`, `config.py`, `sources.py`, `context.py`, `search.py`, `when.py`, `guard.py`, `plug.py`, `proposals.py`, `handoff.py`, `sync.py` y `view.py` aceptan de forma transparente archivos, carpetas, claves y cabeceras del formato español previo (`MEMORIA.md`, `indice.md`, `paginas/`, `bitacora.md`, `fuentes.md`, `ajustes.json`, `resumen`, `vencida-por`, `## Leer siempre`, `## Antes`, `vence`, `dicho el`).
  - Se agregó `tests/test_spanish_compat.py` que verifica de punta a punta una memoria española sin migrar (descubrimiento, lectura, búsqueda/FTS5, consultas históricas, vencimientos, salud, puerta de protección sobre `## Leer siempre`, propuestas, traspasos, enchufe, vista HTML y CLI).
- **Limpieza de datos personales, clientes y rutas locales**:
  - Eliminados `profile.md`, `docs/notas/`, `referencias/` y los diarios internos (`decisiones`, `pendientes`, `registro`, `PRODUCTO`, `FORMATO`).
  - Reemplazadas todas las rutas fijas de discos locales por `tempfile.gettempdir()` o variables de entorno configurables, y todos los nombres reales por ejemplos ficticios (`ana`, `acme`, `shop`, `garden`).
- **Artefactos de publicación OSS**:
  - Nuevos `README.md` (con los 3 comandos de entrada: `memboard install --apply`, `memboard start --apply`, `memboard open`), `LICENSE` (MIT), `pyproject.toml`, `docs/FORMAT.md`, `docs/ARCHITECTURE.md`, `AGENTS.md` en inglés y workflow de GitHub Actions en `.github/workflows/tests.yml` (Ubuntu, macOS y Windows con Python 3.9 y 3.12).

---

## 2. Qué queda en español y por qué

1. **Alias y expresiones regulares de retrocompatibilidad en el código y en `tests/test_spanish_compat.py`**:
   - Necesarios para que cualquier memoria creada antes de la versión pública (por ejemplo `~/Memboard`) siga funcionando tal cual sin migrar archivos ni perder historial.
2. **Los 38 casos sintéticos en `benchmarks/cases/*.json` y `benchmarks/hard-cases/*.json`**:
   - Son diálogos ficticios en español (negocios imaginarios sin datos personales) cuyas expresiones regulares del juez determinista (`benchmarks/judge.py`) evalúan palabras exactas de esos diálogos. Traducir los textos invalidaría las comparaciones con corridas históricas; `benchmarks/case.py` acepta tanto claves JSON en inglés como las originales en español.
3. **Este informe (`docs/INFORME-PUBLICACION.md`) y los mensajes de commit de la rama `publico`**:
   - Redactados en español por requerimiento explícito de la preparación.

---

## 3. Qué pruebas o comportamientos requieren atención en Linux o Windows

La suite completa se validó en macOS (Python 3.9). Los siguientes puntos fueron protegidos en código, pero deben confirmarse en los runners reales de Ubuntu y Windows de `.github/workflows/tests.yml`:

- **Windows — Symlinks (`os.symlink`)**: sin Developer Mode o privilegios de administrador, `os.symlink` lanza `OSError`. Las pruebas de `instructions`, `plug`, `start` y `export` que crean enlaces simbólicos deben omitir el subcaso cuando `os.symlink` falla en Windows sin privilegios.
- **Windows — Permisos POSIX (`chmod 0o600`, `os.X_OK`, shebangs `#!/bin/sh`)**:
  - Los módulos de producción protegen `chmod` con `if os.name != "nt":` y generan lanzadores `.cmd` en `install.py` y comandos compatibles con `cmd.exe` en `hook.py`.
  - En `tests/test_benchmarks.py` y `tests/test_longmemeval.py`, las clases de corredor que invocan ejecutables falsos con shebang POSIX están marcadas con `@unittest.skipIf(os.name == "nt", ...)`.
- **Windows — Cierre de SQLite y archivos temporales**: en Windows un `sqlite3.Connection` abierto impide que `TemporaryDirectory.cleanup()` borre el archivo `.sqlite`. Todos los accesos en `index.py` cierran la conexión explícitamente; conviene verificar que ninguna prueba deje descriptores abiertos en Windows.
- **Windows — Consola UTF-8 y variables de entorno**: `__main__.py` reconfigura `stdout`/`stderr` a UTF-8 cuando el stream soporta `reconfigure()`; `paths.py` y `config.py` leen tanto `XDG_CONFIG_HOME` como `APPDATA`, y las pruebas fijan `HOME` + `USERPROFILE`.
- **Linux — Entorno sin `node` o sin `git`**:
  - `tests/test_ui.py` omite `node --check` si `node` no está instalado (`skipUnless(shutil.which("node"), ...)`).
  - Las pruebas de sincronización Git omiten las verificaciones de Git si `git` no está disponible y usan `GIT_CONFIG_GLOBAL` + `GIT_CONFIG_NOSYSTEM=1` para no tocar la configuración del runner.
  - En runners Linux `macos`-only paths no se asumen, pero conviene confirmar en CI que `test_extensions.py` y `test_load.py` no dependan de rutas exclusivas de macOS (`~/Library/Application Support/...`).

---

## 4. Qué falta decidir antes de la v0.1

1. **Correo, autor e historial de Git antes del primer `push`**:
   - Definir el nombre y correo público del autor en `pyproject.toml` (`authors = [...]`) y en Git.
   - Decidir si se publica la rama `publico` con su historial actual o si se hace un *squash* en un único commit inicial limpio (recomendado para no exponer commits privados previos, correos internos ni archivos borrados del historial de `base`).
2. **Nombre del paquete en PyPI**:
   - Confirmar disponibilidad del nombre `memboard` en PyPI (y en GitHub) antes de etiquetar `v0.1.0`, o elegir un nombre alternativo (por ejemplo `memboard-ai` o `memboard-cli`) manteniendo el ejecutable `memboard`.
3. **Qué subcomandos quedan en la entrada principal de la CLI**:
   - Hoy el parser raíz expone ~34 subcomandos mezclando uso humano diario (`install`, `start`, `open`, `search`, `proposals`, `sync`), uso de agentes (`note`, `propose`, `handoff`, `resume`, `context`, `before`, `undo`) y plomería de ganchos/mantenimiento (`resume --hook`, `capture --hook`, `index`, `provenance`, `upgrade`, `shorten`).
   - Recomendación antes de congelar la v0.1: dejar ~10–12 comandos principales visibles en `memboard --help` y ocultar o agrupar los de plomería/avanzados (o distinguir claramente «Daily commands» vs «Agent & plumbing commands» en la ayuda) para no abrumar a usuarios nuevos.

---

## 5. Conteo de pruebas por archivo (`base` → `publico`)

Cada archivo de `pruebas/` en `base` (`efd4ba8`, **612** pruebas) tiene equivalencia 1:1 en `tests/` de `publico` (**621** pruebas, `+9` netas, sin pérdida de cobertura en ningún archivo). `test_pagina.py` (12 pruebas en `base`) se separó en `test_ui.py` (9 pruebas de vista HTML/JS/CSS) y `test_page.py` (5 pruebas del parser y encabezados/alias de página).

| `base` (`pruebas/`) | Pruebas (`base`) | `publico` (`tests/`) | Pruebas (`publico`) | Diferencia |
|---|---:|---|---:|---:|
| `test_acortar.py` | 25 | `test_shorten.py` | 25 | 0 |
| `test_banco.py` | 27 | `test_benchmarks.py` | 27 | 0 |
| `test_buscar.py` | 18 | `test_search.py` | 18 | 0 |
| `test_captura.py` | 25 | `test_capture.py` | 25 | 0 |
| `test_carga.py` | 10 | `test_load.py` | 10 | 0 |
| `test_conector.py` | 34 | `test_connector.py` | 34 | 0 |
| `test_contexto.py` | 17 | `test_context.py` | 17 | 0 |
| `test_copia.py` | 21 | `test_folder_sync.py` | 21 | 0 |
| `test_cuando.py` | 10 | `test_when.py` | 10 | 0 |
| `test_empezar.py` | 10 | `test_start.py` | 10 | 0 |
| `test_enchufe.py` | 5 | `test_plug.py` | 5 | 0 |
| `test_exportar.py` | 13 | `test_export.py` | 13 | 0 |
| `test_extensiones.py` | 19 | `test_extensions.py` | 19 | 0 |
| `test_gancho.py` | 20 | `test_hook.py` | 20 | 0 |
| `test_grafo.py` | 6 | `test_graph.py` | 6 | 0 |
| `test_guardia.py` | 46 | `test_guard.py` | 46 | 0 |
| `test_hechos.py` | 19 | `test_facts.py` | 22 | +3 |
| `test_indice.py` | 18 | `test_index.py` | 18 | 0 |
| `test_instalar.py` | 19 | `test_install.py` | 19 | 0 |
| `test_instrucciones.py` | 8 | `test_instructions.py` | 9 | +1 |
| `test_longmemeval.py` | 13 | `test_longmemeval.py` | 13 | 0 |
| `test_memoria.py` | 6 | `test_memory.py` | 6 | 0 |
| `test_ordenes.py` | 26 | `test_commands.py` | 27 | +1 |
| `test_origenes.py` | 6 | `test_origins.py` | 6 | 0 |
| `test_otras_ordenes.py` | 17 | `test_extra_commands.py` | 18 | +1 |
| `test_pagina.py` | 12 | `test_ui.py` (9) + `test_page.py` (5) | 14 | +2 |
| `test_perfil.py` | 6 | `test_profile.py` | 6 | 0 |
| `test_procedencia.py` | 15 | `test_provenance.py` | 15 | 0 |
| `test_propuestas.py` | 21 | `test_proposals.py` | 21 | 0 |
| `test_puerta.py` | 15 | `test_gate.py` | 15 | 0 |
| `test_salud.py` | 9 | `test_health.py` | 9 | 0 |
| `test_servir.py` | 27 | `test_serve.py` | 27 | 0 |
| `test_sesiones.py` | 13 | `test_sessions.py` | 13 | 0 |
| `test_sincronizar.py` | 14 | `test_sync.py` | 14 | 0 |
| `test_sueno.py` | 8 | `test_review.py` | 8 | 0 |
| `test_traspaso.py` | 17 | `test_handoff.py` | 17 | 0 |
| `test_ver.py` | 17 | `test_view.py` | 17 | 0 |
| *(nuevo en `publico`)* | 0 | `test_spanish_compat.py` | 1 | +1 |
| **Total** | **612** | **39 archivos** | **621** | **+9** |
