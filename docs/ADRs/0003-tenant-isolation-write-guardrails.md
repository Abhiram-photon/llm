# ADR 0003: Tenant isolation and write-side cache guardrails

## Status

Accepted (Phase 1).

## Context

A shared cache in a multi-tenant gateway is a confidentiality boundary. If
tenant A's cached answer can be served to tenant B, the gateway leaks A's
prompt-derived content and breaks the basic contract of multi-tenancy. The
same risk exists within a tenant for sensitive content: a prompt containing
an email address, phone number, SSN, payment card, or API key, if cached, can
be replayed to later requests that semantically match, including requests
from a different user of the same tenant application. Prompt-injection
payloads create a related risk: an adversarial prompt designed to make the
model produce attacker-chosen output must not be stored and later served as
if it were a legitimate cached answer (cache poisoning).

At the same time, blocking requests that contain PII or injection-like text
would break legitimate use: users paste their own contact details into
prompts, and security researchers legitimately ask models about injection.
The harm is in storage and replay, not in answering the original caller.

## Decision

### Tenant isolation is structural

- Every cache entry is namespaced by
  `(tenant_id, model, temperature_bucket, system_prompt_hash)`. Tenant is
  part of the L1 Redis key itself
  (`l1:{tenant_id}:{model}:{temp_bucket}:{sys_hash}:{payload_hash}`) and a
  mandatory payload filter on every L2 vector search, alongside model,
  temperature bucket, system prompt hash, and expiry.
- There is no code path that reads cache without the caller's tenant in the
  namespace. Namespace construction is a single shared code path used by
  both tiers, covered by the tenant-isolation integration test: the same prompt
  from a second tenant must be a miss, never a hit on the first tenant's
  entry.
- Auth and rate limiting run before cache lookup, so unknown, revoked, or
  over-limit keys cannot read cached content at all.
- Admin cache inspection and purge are tenant-scopable
  (`POST /admin/cache/purge {tenant_id}`), and purge clears both tiers.
- API keys are stored as SHA-256 hashes with a display prefix; plaintext is
  returned once at creation. A database leak does not directly yield usable
  keys.

### Guardrails gate writes, not requests

- Before any cache write, messages are scanned for:
  - PII patterns: email addresses, phone numbers, US SSNs, Luhn-valid payment
    card numbers, API-key-shaped strings.
  - Prompt-injection signatures, for example instructions to ignore previous
    instructions or to reveal the system prompt.
- On a match, the provider response is still returned to the caller with
  cache status `MISS` (or `BYPASS` if bypass was requested), and **nothing is
  written** to L1 or L2. A repeat of the same prompt is a miss again; this is
  asserted directly in the integration tests for
  both an email-bearing prompt and an injection prompt.
- Guardrail decisions are not exposed as a distinct cache status. Adding a
  `BLOCKED` status would tell an attacker exactly which payloads trip the
  scanner, turning the header into an oracle for evasion tuning.

## Consequences

Positive:

- Cross-tenant cache leakage requires breaking namespace construction itself,
  not merely forgetting a filter in one handler. The PRD treats any
  cross-tenant hit as a severity-1 defect, and the integration suite tests it
  directly.
- Sensitive and adversarial exchanges are answered but never stored, so they
  cannot be replayed to later requests. This removes the main cache-poisoning
  and PII-replay vectors without breaking legitimate prompts.
- Tenant-scoped purge gives operators a precise incident-response tool:
  evict one tenant's cache without flushing everyone.

Negative / costs:

- Pattern-based PII detection has false negatives (obfuscated, split, or
  unstructured PII) and false positives (order numbers that pass Luhn,
  test data). Guardrails reduce risk; they are not a DLP product and do not
  make it safe to send PII to the gateway. This limit is stated in the PRD
  non-goals and the threat model.
- Injection signature matching is similarly bypassable by rephrasing. It
  stops commodity payloads from being cached; it does not stop injection
  against the provider itself, which remains the application/provider's
  problem.
- False positives cost hit ratio: a benign prompt matching a pattern is
  never cached. Accepted, because the failure mode is a miss, not a leak.
- Namespace fragmentation (per tenant/model/temperature/system prompt)
  reduces hit ratio versus a global cache. That is the price of isolation
  and correctness, and it is not negotiable for tenant separation.

Alternatives considered:

- **Global cache with tenant filter applied at read time only**: a single
  missed filter leaks across tenants. Rejected in favor of tenant-in-key
  structure.
- **Blocking PII/injection requests with 4xx**: breaks legitimate use and
  turns the gateway into a content-moderation product, which is a stated
  non-goal.
- **Redact-then-cache**: storing a redacted prompt/answer pair risks serving
  redacted or mismatched content on semantic hits and creates a false sense
  of safety. Rejected for Phase 1.
- **Per-tenant Qdrant collections**: stronger physical separation, but
  unbounded tenant count makes collection management and upgrades painful.
  Mandatory payload filters plus tenant-in-key L1 achieve the required
  isolation with one collection; revisit if a compliance requirement demands
  physical separation.
