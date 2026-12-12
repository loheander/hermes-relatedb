# ADR-0023: A proposals CLI, and rejecting USER.md proposals

- Status: Accepted
- Date: 2026-12-12
- Amends: ADR-0013, ADR-0018
- Relates to: #128, #122

## Context

Dream Mode leaves two kinds of item for a person: pending `USER.md` proposals (`(:ProfileProposal)`, ADR-0013) and, with `dream_strict_provenance` on, held-back decisions (`(:HeldBack)`, ADR-0018). The provider has methods to resolve them, but nothing in Hermes calls them and there was no command, so a person could act only by writing Python. A `USER.md` proposal also had no way to be declined: it could only stay pending.

## Decision

- `hermes relatedb-memory proposals` has the subcommands `list`, `approve`, `reject`, `reassign` and `approve-episode`. Each is a thin call to a provider method (`dream_proposals`, `approve_dream_proposal`, `reject_dream_proposal`, `approve_held_back`, `reject_held_back`, `reassign_held_back`, `approve_held_back_episode`), so the rules of ADR-0013 and ADR-0018 apply unchanged. Review stays a provider and CLI action and is never an agent tool, so the model cannot release its own proposals.
- The command needs no gateway and no model. It uses the provider the caller passed, else builds one for the profile exactly as `dream --task` does (`RelateDBMemoryProvider.initialize` with the profile's `HERMES_HOME`), and shuts it down afterwards. A store held by another writer fails with a message, not a stack trace.
- `reject_dream_proposal` marks a pending `USER.md` proposal `rejected` and writes nothing to `USER.md`. The proposal stays in the store, so the Dream pass still finds its text among the known proposals and never proposes it again. Rejecting a rejected proposal changes nothing; rejecting an approved one is an error, because its text is already in `USER.md`. Approving a rejected proposal changes nothing.
- `list` shows both kinds, pending first, with `--status pending|approved|rejected|all` (`approved` includes `reassigned`; `all` also shows `superseded`). A held-back item shows its label, and the model's proposed text only with `--show-decision`. `--json` prints one object with sorted keys, so the output is stable. Every item says where an approval lands: the `USER.md` path, or the `dream/<scope>/<topic>` slot.
- `approve` and `reject` take several ids. Every id is looked up first; an unknown id exits non-zero with a message and changes nothing. Item failures (for example an already resolved held-back item) are reported per id and make the exit code non-zero. `approve --all-pending [--kind profile|held-back]` skips held-back items that name no project, which can only be reassigned.

## Consequences

- A rejected `USER.md` proposal is kept as history instead of being deleted, like every other Dream record.
- Each held-back resolution is still a `(:DreamRun)` of mode `review`, so `dream --rollback` reverts what an approval wrote. A `USER.md` approval is not rolled back by it, as before.
