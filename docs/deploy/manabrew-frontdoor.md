---
id: deploy.manabrew-frontdoor
title: Manabrew frontdoor
doc_type: runbook
status: active
summary: Separate HTTPS virtual host for the Manabrew application on the shared Commonserver ingress.
relations:
  - type: relates_to
    target: infra/caddy/Caddyfile.vps
  - type: relates_to
    target: infra/compose/compose.vps.override.yml
  - type: relates_to
    target: docs/deploy/vps.md
---
# Manabrew frontdoor

The public origin is `https://magic.commonthing.net`. Commonthing owns only
the TLS virtual host and a read-only mount of the dedicated socket directory
`/var/lib/manabrew-frontdoor` at `/run/manabrew-frontdoor`.

Manabrew (alexdermohr/magic, issue 163) owns the separate listener
`http.sock`, its access gate, static release, account proxy and WebSocket
relay. The backend must enforce application-specific authentication on all
private files and relay connections before public activation. It must not
expose personal data or administrative endpoints to anonymous clients. No
credentials belong in this repository. The socket directory must be managed
by the host operator, not writable by the shared ingress, and must not
contain sockets for unrelated services. Missing or unavailable backend fails
closed with 503; there is no fallback into commonThing.

The shared ingress keeps its existing pinned ingress network and trust
boundary. Activate only through the normal production admission and exact
release process. Before declaring delivery complete, verify unauthenticated
denial, authorized installation and offline relaunch, public TLS, same-origin
API and WebSocket paths, and unchanged existing public routes. Keep the
previous Manabrew origin and browser data intact. Rollback uses the normal
ingress release rollback and stops only the Manabrew socket listener.
