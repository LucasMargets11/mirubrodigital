# PROD-W1 — Estabilización del build productivo de la web

Fecha: 2026-12-03 · Rama: `feat/recepcionista` · Alcance: `apps/web` (imagen `runner`).

## Reproducción (antes)

`docker build --target runner apps/web` fallaba en `next build`:

```
src/components/admin/admin-whatsapp-channel-actions.tsx(159,46): error TS2322:
Type 'Promise<AdminWhatsAppRevokeResponse> | Promise<AdminWhatsAppDeactivateResponse>'
is not assignable to type 'Promise<AdminWhatsAppRevokeResponse>'.
```

Además la imagen no era reproducible: el Dockerfile hacía `npm install` copiando
`package-lock.json*`, que no existe en `apps/web`; el lockfile versionado es
`pnpm-lock.yaml` (pnpm 10). Resultado: resolución libre de rangos (la imagen
resolvía Next 16.4.6 frente a 16.2.3 del lockfile).

## Causas

1. **TS2322 real** (también con el TypeScript 5.9.3 bloqueado): en `run(kind, () => cond ? revoke() : deactivate())`
   `T` se infería solo de la primera rama del ternario. El «tsc local pasa» de PROD-10E3A.1
   venía de un `tsconfig.tsbuildinfo` incremental obsoleto, no de la versión de TypeScript.
2. **Dockerfile ↔ lockfile inconsistentes**: npm sin lockfile en lugar de pnpm con `pnpm-lock.yaml`.
3. `tsconfig.tsbuildinfo` (incremental) y `.pnpm-store` del host entraban en el contexto de build.

## Correcciones

- `admin-whatsapp-channel-actions.tsx`: argumento de tipo explícito
  `run<AdminWhatsAppRevokeResponse | AdminWhatsAppDeactivateResponse>(…)`. Sin casts; ambos
  tipos comparten `outcome` y `channels`, que es lo único que se lee. Sin cambio funcional.
- `package.json`: `"packageManager": "pnpm@10.34.9"` (fuente única de la versión de pnpm).
- `Dockerfile` (stage `deps`): copia `package.json` + `pnpm-lock.yaml` (sin glob opcional),
  instala esa versión de pnpm y ejecuta `pnpm install --frozen-lockfile`.
- `.dockerignore`: `.pnpm-store` y `*.tsbuildinfo`.

Ninguna dependencia actualizada; lockfile intacto.

## Validación

| Chequeo | Resultado |
|---|---|
| `tsc --noEmit` (deps bloqueadas, TS 5.9.3) | 0 errores (antes: el TS2322) |
| `eslint` del archivo tocado | limpio |
| `eslint .` | 1 error preexistente no relacionado (`features/leads/__tests__/inbox-poll.test.tsx`, react/display-name) + warnings |
| vitest admin WhatsApp/readiness (5 archivos) | 87/87 |
| `next build` (Next 16.2.3 del lockfile) | OK, 151 páginas |
| Imagen `runner` con los build args de `infra/docker-compose.yml` | OK (326 MB), arranca como `nextjs`, `/` → 200 |

## Observaciones (sin cambios, fuera de alcance)

- **Build args obligatorios**: con `NEXT_PUBLIC_API_URL` vacío (build sin args) el prerender de `/`
  supera 60 s ×3 y el build falla (fetch del blog con URL relativa). Compose siempre lo pasa
  (default `http://localhost:8000`); cualquier build manual debe pasarlo.
- **Fuentes de Google en build**: un intento falló con
  `Can't resolve '@vercel/turbopack-next/internal/font/google/font'` y el siguiente pasó con el mismo
  código y versión: depende de la red hacia Google Fonts en tiempo de build.
- pnpm 10 omite los build scripts de `esbuild`/`sharp`/`unrs-resolver` (binarios precompilados; el build no los necesita).
- `package.json`/`package-lock.json` raíz declaran un workspace npm con `apps/web` (overrides de `@types/react`) que el
  Dockerfile no usa; queda como deuda.
