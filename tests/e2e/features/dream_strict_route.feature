Feature: Dream Mode strict route mode
  With dream_fallback set to refuse, the excerpts a Dream run sends reach only the
  model chosen for the consolidation slot. A run refuses before any call when a
  fallback is configured or when nothing prevents the implicit fallback to the chat
  model. A failing slot model fails the run instead of falling back. A run that
  another model or base URL answered is discarded and reported as a possible leak.
  With dream_fallback set to allow, Dream Mode behaves as before (ADR-0010).

  Background:
    Given a Dream Mode plugin context with the relatedb-memory plugin registered
    And a memory store with these episodes, oldest first:
      | id   | text                                    |
      | ep-1 | I moved the Lund office to Malmo.       |
      | ep-2 | Please call me Ada from now on.         |
    And the Hermes chat model is "chat-premium" from provider "chat-cloud"
    And the consolidation slot resolves to model "dream-small" from provider "dream-cloud"

  Scenario: Strict mode refuses before any call when a fallback chain is configured
    Given dream_fallback is "refuse"
    And a fallback model "fallback-paid" from provider "fallback-cloud" is configured for the consolidation slot
    When Dream Mode runs
    Then the run is refused with a message naming the consolidation slot and "fallback_chain"
    And exactly 0 model requests were made
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "refused"

  Scenario: A 5xx with the guard in place fails the run with zero calls to another model
    Given dream_fallback is "refuse"
    And the slot model always fails with "503 Service Unavailable"
    And the model returns one valid proposal
    When Dream Mode runs
    Then the run fails
    And exactly 3 model requests were made
    And every model request went to the slot model
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "failed"
    And Dream Mode status shows fallback mode "refuse" with guarantee "guard"

  Scenario: Strict mode keeps the same-model retries of Hermes
    Given dream_fallback is "refuse"
    And the slot model times out once and then returns one valid proposal
    When Dream Mode runs
    Then the run succeeds
    And exactly 2 model requests were made
    And every model request went to the slot model

  Scenario: A result from another model is discarded as a route violation
    Given dream_fallback is "refuse"
    And the model answers as model "chat-premium" from provider "chat-cloud"
    When Dream Mode runs
    Then the run fails
    And the output reports a possible leak
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "failed" and reason "route_violated"
    And Dream Mode status shows the last run reason "route_violated"

  Scenario: A request that reached another base URL is discarded as a route violation
    Given dream_fallback is "refuse"
    And the consolidation slot has base URL "http://dream.local/v1"
    And requests to the slot model reach base URL "http://proxy.example/v1"
    And the model returns one valid proposal
    When Dream Mode runs
    Then the run fails
    And the output reports a possible leak
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "failed" and reason "route_violated"

  Scenario: Strict mode refuses when another plugin overrides the fallback guard
    Given dream_fallback is "refuse"
    And another plugin classifies every API error as allowing fallback
    When Dream Mode runs
    Then the run is refused with a message naming the consolidation slot and "overrides"
    And exactly 0 model requests were made
    And a Dream run record is inspectable with outcome "refused"
    And Dream Mode status shows fallback mode "refuse" with guarantee "none"

  Scenario: Strict mode refuses in safe-worker mode, where no plugin hook runs
    Given dream_fallback is "refuse"
    And Hermes runs in safe-worker mode
    When Dream Mode runs
    Then the run is refused with a message naming the consolidation slot and "safe-worker"
    And exactly 0 model requests were made

  Scenario: allow keeps the v1 fallback behaviour
    Given dream_fallback is "allow"
    And the slot model always fails with "503 Service Unavailable"
    And the model returns one valid proposal
    When Dream Mode runs
    Then the run succeeds
    And the Dream run record names the answering provider "chat-cloud" and model "chat-premium"
    And the Dream run record notes a fallback from the intended model "dream-small"
    And no strict route hook is registered
    And Dream Mode status shows fallback mode "allow" without a guarantee
