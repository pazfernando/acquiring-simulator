# ADR — Conventional event history pagination

**Accepted by Fernando Paz on 2026-12-16.** Acquiring Simulator, WI-ACQ-OBS-001 / WI-ACQ-DELIVERY. Applies to the console and its Test delivery path.

## Decision

Use the transaction's existing event sequence to paginate. Authenticate each request with the ordinary login access token and authorize the requested transaction against the current mandate. Page parameters grant no access.

    GET /console/v1/transactions/{id}/events?after=100&limit=50

Return up to 50 authorized events with sequence strictly greater than 100, ordered by sequence. Start at zero. The client advances using the last contiguous position actually covered. A position is a number, not a credential. New events may appear between requests. A page does not certify the preceding history or determine any payment outcome.

## Why

The user wants to browse history, not manage a second session. The event sequence already locates the next page. The existing login and authorization checks decide who can read it.

## Scope and consequences

- Remove pagination tokens, signing and verification, dedicated keys and secret dependencies from the active application, browser and Test delivery path. Do not substitute an opaque handle, snapshot identifier, allocation counter or server-side pagination session. Do not require a live connection to read history.
- Keep per-request authorization, bounded reads, truthful gaps and retention, deduplication and independent live notifications. Do not resend payments, infer missing events or claim a fixed view across requests. Keep CloudFront protections, WebSocket authentication and unrelated secrets unchanged.
- Do not create or grant runtime access to a pagination secret for new installations. Preserve existing resources against accidental destruction. No deployment, credential access, external publication or destructive migration is authorized here.

## Precedence

This decision replaces the signed cursor, cross-page read-pass and exact continuation mechanics of D-6/R-2, O6 and C-1–C-4 for this scope, including the [superseded numeric snapshot proposal](revisions/full-plan-20261216/v4/pagination-r2.md) and its proposed allocator and live binding. Do not restore them as prerequisites. Preserve historical evidence. See the [work item](revisions/full-plan-20261216/WORK_ITEM.md) and [FER-3](https://linear.app/pazfernando/document/wi-acq-obs-001-requirements-specification-565b3849d73a). Linear remains the official record; this local decision does not claim an external edit, implementation or acceptance.
