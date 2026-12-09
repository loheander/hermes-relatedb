Feature: Dream Mode model routing and transparency
  Dream Mode reads conversation excerpts and proposes consolidations through
  Hermes, on a dedicated auxiliary model slot. The user chooses that model
  explicitly and can always see which provider and model would receive the
  excerpts, and which fallbacks Hermes may use when that model fails. Dream Mode
  never starts on the chat model by accident: a slot that is not fully chosen is
  refused before any call. Hermes may still fall back when the chosen model fails,
  and the run records which model answered.

  Background:
    Given a Dream Mode plugin context with the relatedb-memory plugin registered
    And a memory store with these episodes, oldest first:
      | id   | text                                    |
      | ep-1 | I moved the Lund office to Malmo.       |
      | ep-2 | Please call me Ada from now on.         |
      | ep-3 | The staging database is called orchid.  |
    And the Hermes chat model is "chat-premium" from provider "chat-cloud"

  @pending_56
  Scenario: Dream calls use the consolidation slot, never the chat model
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And the model returns one valid proposal
    When Dream Mode runs
    Then the run succeeds
    And exactly 1 model call was made
    And every model call went through the consolidation slot
    And no model call used the chat model

  @pending_56
  Scenario: A run refuses when the consolidation slot is unset, even with a chat model configured
    Given the consolidation slot has no provider or model chosen
    When Dream Mode runs
    Then the run is refused with a message naming the consolidation slot and how to set it
    And exactly 0 model calls were made
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "refused"

  @pending_56
  Scenario: A dry run with no model chosen is refused and calls nothing
    Given the consolidation slot has no provider or model chosen
    When Dream Mode runs with --dry-run
    Then the run is refused with a message naming the consolidation slot and how to set it
    And exactly 0 model calls were made
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "refused"

  @pending_56
  Scenario: A slot with a provider but no model is refused
    Given the consolidation slot has provider "dream-cloud" but no model
    When Dream Mode runs
    Then the run is refused with a message naming the consolidation slot and how to set it
    And exactly 0 model calls were made
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "refused"

  @pending_56
  Scenario Outline: A custom provider without a base URL or key is refused
    Given the consolidation slot has model "dream-small" from provider "<provider>" without a base URL or key
    When Dream Mode runs
    Then the run is refused with a message naming the consolidation slot and how to set it
    And exactly 0 model calls were made
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "refused"

    Examples:
      | provider   |
      | custom     |
      | openrouter |

  @pending_56
  Scenario: A configured fallback is shown and does not stop the run
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And a fallback model "fallback-paid" from provider "fallback-cloud" is configured for the consolidation slot
    And the model returns one valid proposal
    When Dream Mode runs
    Then the run succeeds
    And exactly 1 model call was made
    And the output names the configured fallback provider "fallback-cloud" and model "fallback-paid"
    And the output warns that Hermes may fall back to it or to the chat model, which can receive excerpts and incur cost

  @pending_56
  Scenario: A configured fallback is shown in a dry run
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And a fallback model "fallback-paid" from provider "fallback-cloud" is configured for the consolidation slot
    And the model returns one valid proposal
    When Dream Mode runs with --dry-run
    Then the run succeeds
    And the output names the configured fallback provider "fallback-cloud" and model "fallback-paid"
    And the output warns that Hermes may fall back to it or to the chat model, which can receive excerpts and incur cost

  @pending_56
  Scenario: A configured fallback is shown in status, which sends nothing
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And a fallback model "fallback-paid" from provider "fallback-cloud" is configured for the consolidation slot
    When Dream Mode status is requested
    Then exactly 0 model calls were made
    And the output names the configured fallback provider "fallback-cloud" and model "fallback-paid"
    And the output warns that Hermes may fall back to it or to the chat model, which can receive excerpts and incur cost

  @pending_56
  Scenario: A failing slot model falls back and the run completes, recording the model that answered
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And the slot model always fails with "provider unavailable"
    And the model returns one valid proposal
    When Dream Mode runs
    Then the run succeeds
    And the output warns that a fallback model was used
    And the Dream run record names the answering provider "chat-cloud" and model "chat-premium"
    And the Dream run record notes a fallback from the intended model "dream-small"
    And a Dream run record is inspectable with outcome "completed"

  @pending_56
  Scenario: A rejected request fails the run, because Hermes never falls back on it
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And the slot model rejects every request with "invalid request"
    When Dream Mode runs
    Then the run fails
    And exactly 1 model call was made
    And every model call went through the consolidation slot
    And no model call used the chat model
    And Dream Mode status records the failure "invalid request" for model "dream-small"
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "failed"

  @pending_56
  Scenario: A run fails when the slot model and every fallback fail
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And the slot model always fails with "provider unavailable"
    And the chat model always fails with "provider unavailable"
    When Dream Mode runs
    Then the run fails
    And Dream Mode status records the failure "provider unavailable" for model "dream-small"
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "failed"

  @pending_56
  Scenario Outline: A local model runs the same scenario as a cloud model
    Given the consolidation slot resolves to model "<model>" from provider "<provider>"
    And the model returns one valid proposal
    When Dream Mode runs
    Then the run succeeds
    And every model call went through the consolidation slot
    And the run report names provider "<provider>" and model "<model>"

    Examples:
      | provider     | model       |
      | dream-cloud  | dream-small |
      | local-ollama | qwen3-8b |

  @pending_56
  Scenario: A dry run calls the model, shows where excerpts go, and warns about cost
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And the model returns one valid proposal
    When Dream Mode runs with --dry-run
    Then the run succeeds
    And the output names the consolidation slot, provider "dream-cloud" and model "dream-small"
    And the output warns that the model call can incur charges
    And exactly 1 model call was made
    And every model call went through the consolidation slot
    And active memory is unchanged
    And a Dream run record is inspectable as a dry run

  @pending_56
  Scenario: Status shows the resolved provider and model and sends nothing
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    When Dream Mode status is requested
    Then the output names the consolidation slot, provider "dream-cloud" and model "dream-small"
    And exactly 0 model calls were made

  @pending_56
  Scenario: Status says so when no model has been chosen
    Given the consolidation slot has no provider or model chosen
    When Dream Mode status is requested
    Then the output says no Dream Mode model is chosen
    And exactly 0 model calls were made

  @pending_56
  Scenario: A transient failure is retried on the same model by Hermes, within a bound
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And the slot model times out once and then returns one valid proposal
    When Dream Mode runs with a 30 second timeout
    Then the run succeeds
    And exactly 2 model requests were made
    And every model call went through the consolidation slot
    And no model call used the chat model
    And every model call carried a 30 second timeout

  @pending_56
  Scenario: Retries stop at the bound, counting the plugin retries and the Hermes retries, and the failure is recorded
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And Hermes retries a transient error 1 time on the same model
    And Hermes has no fallback model available
    And the slot model always times out
    When Dream Mode runs with a 30 second timeout and 1 retries
    Then the run fails
    And exactly 4 model requests were made
    And every model call went through the consolidation slot
    And every model call carried a 30 second timeout
    And Dream Mode status records the failure "timed out" for model "dream-small"
    And active memory is unchanged
    And a Dream run record is inspectable with outcome "failed"

  @pending_56
  Scenario: Hermes does not retry a rate limit on the same model
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And Hermes has no fallback model available
    And the slot model always fails with a rate limit "too many requests"
    When Dream Mode runs
    Then the run fails
    And exactly 1 model request was made
    And a Dream run record is inspectable with outcome "failed"

  @pending_56
  Scenario: Only the episodes in the batch are sent, as quoted data
    Given the consolidation slot resolves to model "dream-small" from provider "dream-cloud"
    And the model returns one valid proposal
    When Dream Mode runs with a batch of 2 episodes
    Then the run succeeds
    And the model received the text of "ep-1" and "ep-2" as quoted data
    And the model did not receive the text of "ep-3"
    And the instructions to the model contain no episode text
    And the model received no stored facts or entities beyond the proposal schema
