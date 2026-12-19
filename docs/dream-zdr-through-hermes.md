# Dream Mode and OpenRouter ZDR through Hermes: mini-spike and decision

Spike for #161 (follow-up to #158, Refs #33). Date: 2026-12-19. Hermes v1.0.0 (2026.9.24, 2e0157dd).

## Question

#158 found that the default Mistral endpoint on OpenRouter (`mistral/contributor`) is not zero data retention (ZDR), and that Hermes can pass `provider.zdr` through `auxiliary.<task>.extra_body`. That path was read in the source, not run. #161 asked three things: does it work through a real Hermes, should `dream --status` and the route report show and warn about ZDR, and should a strict run (ADR-0016) refuse an openrouter route without ZDR.

## What was run

One paid dry run through the installed Hermes, with this slot configuration in `~/.hermes/config.yaml`:

```yaml
auxiliary:
  relatedb_consolidation:
    provider: openrouter
    model: mistralai/mistral-5-nano
    base_url: https://openrouter.ai/api/v1
    key_env: OPENROUTER_API_KEY
    extra_body:
      provider:
        zdr: true
        allow_fallbacks: false
```

Commands: `hermes relatedb-memory dream --status` (no model call), then `hermes relatedb-memory dream --dry-run` (one model call, nothing applied, checkpoint unchanged), then `--status` again to read the recorded run.

## Result

- The call went through Hermes `ctx.llm` to OpenRouter and completed: run `dr-09591fe3f07a`, outcome `completed`, 2 episodes read, 0 proposals, 0 failures, about 3 seconds.
- The recorded run names provider `custom` (Hermes reports `custom` because the slot sets `base_url`) and model `mistralai/mistral-5-nano`.
- With `allow_fallbacks: false` and `zdr: true` in the request, a request that no ZDR endpoint could serve would have failed with a routing error. It did not.

## What this does not show

- **Not verified: which endpoint served the call.** Neither Hermes nor the plugin records the OpenRouter endpoint tag, and OpenRouter's response does not name it. Confirming `mistral/zdr` rather than `mistral/contributor` needs the OpenRouter activity log for that call (about 2026-12-19 09:04 UTC) or the billed cost. This was not done here. Until someone has looked, the end-to-end claim is "the call completes with `extra_body` set", not "the served endpoint was ZDR".
- One call on a two-episode batch with no proposals. It exercises the request path, not model quality.
- The dry run ran with `dream_fallback: allow`, so ADR-0016 route verification was not active.

## Decision (maintainer, 2026-12-19)

1. **Strict mode stays about the model.** ADR-0016 protects "excerpts reach only the chosen model". Retention is not part of that promise. A strict run does not refuse an openrouter route without ZDR. No ADR change.
2. **The plugin does not show or warn about ZDR.** `dream --status` and the route report stay as they are, for every provider. ZDR is an OpenRouter concept and the plugin works with any provider Hermes supports. What a provider retains is the user's configuration and their provider's terms, not something the plugin can check.
3. **The plugin does its best not to fall back to another provider or model slot.** That is the existing `dream_fallback` setting and ADR-0010 and ADR-0016. It is the only routing guarantee the plugin makes.
4. **Documentation says so.** CONFIGURATION.md and the README keep the `extra_body` example for OpenRouter users, state that retention is the user's to configure and check, and no longer describe the missing status line as a gap.

Rejected alternatives: a ZDR line in `--status` (config-only, so it would imply a guarantee it cannot give, and is OpenRouter specific); a `dream_require_zdr` setting (same reason); recording the OpenRouter generation id per run (provider specific storage for one provider).

## Outcome for #161

| Acceptance criterion | Outcome |
| --- | --- |
| Verify end to end through a real Hermes | The request path works with `extra_body` set. The served endpoint was not checked; see above. |
| `dream --status` and the route report show and warn about ZDR | Declined, provider specific. |
| Decide whether strict refuses a non-ZDR openrouter route | Decided: no. |
