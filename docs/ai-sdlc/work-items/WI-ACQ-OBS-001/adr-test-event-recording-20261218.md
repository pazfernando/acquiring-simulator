# TEST Operation A — recording critical events

**Decision: Fernando Paz, 18 December 2026.** The demo has no defined critical-event allocation. This local successor to [the TEST decision](../WI-ACQ-DELIVERY/adr-test-iam-issuer-20261218.md) resolves only the pending event-capacity question. It amends [FER-3](https://linear.app/pazfernando/document/wi-acq-obs-001-requirements-specification-565b3849d73a) (2026-12-18T12:58:15.207Z) for TEST without claiming publication. FER-2, future capability decisions, provider limits and other environments are outside this change.

No demo critical-event quota or reservation applies. Do not require, derive, assign, store, check or consume a critical-event budget or slots for configuration, pipeline, Terraform, installation, enrollment, startup, admission, dispatch, observation, result or late evidence. No constant, fallback, automatic sizing or hidden equivalent replaces it. Event counts must not prevent an otherwise valid transition.

Keep the common task manifest. Commit the business change, critical event, sequence head, deduplication and applicable receipt together. A failed required write gates that transition without a sequence hole. A lost notification or dropped task does not. Only the original invocation may send once after durable intent. Preserve authority, original references, possible-send uncertainty and one verified late confirmation. Never infer confirmation from a trace. Retain seven-day same-source history and the joined G5-12 browser demonstration.

## TEST contract and vector overrides

Apply these substitutions by ID to the OBS vectors and [adopted rev3](design/contract-deltas/continuation-rev3-20261123/contracts.md) responses, setup overlays and WebSocket fixtures. Original files, historical counts and hashes are evidence. Ignore the critical C/R parameters and retired case labels. All other assertions stand. These are expectations, not execution results.

| Case | Active setup and oracle |
|---|---|
| C3 H21 / H22 | Keep H21: proven new unsent admission failure returns 503, null, NOT_DISPATCHED, BUSINESS_ADMISSION_UNAVAILABLE, no claim/event/send. Retire H22 entirely, including its response bytes. No substitute error. Ambiguity never proves unsent. |
| H24 | One historical send, committed approval, live lag. Keep the 200 COMPLETED response, AUTH-001, TX-001, CORR-002 and original CORR-001, PARTIAL/STALE, LIVE_DELIVERY_LAG. Zero additional claims or sends. |
| W17 / W18 | W17 uses only the independent per-connection control limit Q: at Q refuse the next control, zero financial effects. W18: best-effort task failure leaves a gap, no failed-task sequence and no financial block. |
| O1/O3, async A01 | Empty source and journal: claim and consultable event 1 with head and dedupe commit together or neither. No projection copy. |
| Async A13–15 | Retire threshold, warning and exhaustion tests. A13 notifier outage still permits a valid claim when required storage succeeds. |
| Async A16 / A19, O8 | Admit correlated late proof once with business confirmation and event, no resend. Expire event 1 while 3 remains: advance expiry revision and mark the explicit range and expired dedupe without a silent hole. Keep business links and evidence. |
| State S13, OBS-20 | Notifier, WebSocket and query unavailable; journal and event table healthy. V01 and timely V02 yield one authorization, atomic evidence and HTTP 200 APPROVED. Recover history from that source when available. |
| OBS-28 | Measure retained-source recovery, expiry and delivery on a bounded dataset. Service safeguards and truthful truncation still apply. |

For installation use the [TEST guide](../../../test-installation.md). Reject legacy fields and configuration drift. No data migration, cleanup, new grant or release is authorized.
