Feature: Typed observations derived through the scheduled maintenance task
  The idle task relatedb-dream-maintenance derives typed observations as its first step
  (ADR-0017, ADR-0011), behind the same route refusal and strict checks as the manual dream.

  Scenario: The scheduled task derives observations that the pattern pass can read
    Given Dream Mode is on with a chosen model slot and captured episodes
    And the LLM will propose one observation citing the first episode
    When the idle task "relatedb-dream-maintenance" fires
    Then the observation is stored with a DreamRun tagged with the maintenance task
    And the pattern pass is shown the observation

  Scenario: An unset model slot refuses the scheduled observation step
    Given Dream Mode is on without a chosen model slot and with captured episodes
    When the idle task "relatedb-dream-maintenance" fires
    Then no model call is made and no observation is stored
    And a refused DreamRun is recorded

  Scenario: With Dream Mode off nothing is scheduled and no model call is made
    Given Dream Mode is off and there are captured episodes
    Then no maintenance task is registered and no model call is made
