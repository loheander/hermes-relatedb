@pending_68
Feature: Strict provenance for Dream Mode project decisions (opt-in, #68)
  With dream_strict_provenance on, a project decision is stored only when the
  project the model names matches the project of its source episode. Anything
  else is held back for review and is never recalled until a user approves or
  reassigns it. Part of #68, amends ADR-0013 (Proposed ADR-0018).

  Scenario: A decision whose source episode has no project is held back
    Given strict provenance is on
    And a conversation recorded in a session with no project
    When a Dream Mode run in which the model names project "project-a" for the decision "Billing uses PostgreSQL 16"
    Then one decision is held back with reason "scope_unverified" and text "Billing uses PostgreSQL 16"
    When a fresh session in project "project-a" asks "Which database does billing use?"
    And a fresh session with no project asks "Which database does billing use?"
    Then the answer in project "project-a" does not contain "Billing uses PostgreSQL 16"
    And the answer with no project does not contain "Billing uses PostgreSQL 16"
    And no USER.md proposal mentions "PostgreSQL"

  Scenario: A decision whose episode project disagrees with the named project is held back
    Given strict provenance is on
    And a conversation recorded in a session in project "project-b"
    When a Dream Mode run in which the model names project "project-a" for the decision "Billing uses PostgreSQL 16"
    Then one decision is held back with reason "scope_unverified" and text "Billing uses PostgreSQL 16"
    When a fresh session in project "project-a" asks "Which database does billing use?"
    And a fresh session in project "project-b" asks "Which database does billing use?"
    Then the answer in project "project-a" does not contain "Billing uses PostgreSQL 16"
    And the answer in project "project-b" does not contain "Billing uses PostgreSQL 16"

  Scenario: A decision whose episode project matches is stored without review
    Given strict provenance is on
    And a conversation recorded in a session in project "project-a"
    When a Dream Mode run in which the model names project "project-a" for the decision "Billing uses PostgreSQL 16"
    Then no decision is held back
    When a fresh session in project "project-a" asks "Which database does billing use?"
    Then the answer in project "project-a" contains "Billing uses PostgreSQL 16"

  Scenario: An approved decision is recalled in its project only and replaces the earlier one
    Given strict provenance is on
    And a conversation recorded in a session in project "project-a"
    And a Dream Mode run in which the model names project "project-a" for the decision "Billing uses MySQL"
    And a conversation recorded in a session in project "project-b"
    And a Dream Mode run in which the model names project "project-a" for the decision "Billing uses PostgreSQL 16"
    When the user approves the held back decision "Billing uses PostgreSQL 16"
    And a fresh session in project "project-a" asks "Which database does billing use?"
    And a fresh session in project "project-b" asks "Which database does billing use?"
    And a fresh session with no project asks "Which database does billing use?"
    Then the answer in project "project-a" contains "Billing uses PostgreSQL 16"
    And the answer in project "project-a" does not contain "Billing uses MySQL"
    And the answer in project "project-b" does not contain "Billing uses PostgreSQL 16"
    And the answer with no project does not contain "Billing uses PostgreSQL 16"
    And the answer with no project does not contain "Billing uses MySQL"
    And no decision is held back

  Scenario: A reassigned decision is recalled in the project the user chose
    Given strict provenance is on
    And a conversation recorded in a session with no project
    And a Dream Mode run in which the model names project "project-b" for the decision "Billing uses PostgreSQL 16"
    When the user reassigns the held back decision "Billing uses PostgreSQL 16" to project "project-a"
    And a fresh session in project "project-a" asks "Which database does billing use?"
    And a fresh session in project "project-b" asks "Which database does billing use?"
    Then the answer in project "project-a" contains "Billing uses PostgreSQL 16"
    And the answer in project "project-b" does not contain "Billing uses PostgreSQL 16"

  Scenario: A rejected decision is never recalled
    Given strict provenance is on
    And a conversation recorded in a session with no project
    And a Dream Mode run in which the model names project "project-a" for the decision "Billing uses PostgreSQL 16"
    When the user rejects the held back decision "Billing uses PostgreSQL 16"
    And a fresh session in project "project-a" asks "Which database does billing use?"
    Then the answer in project "project-a" does not contain "Billing uses PostgreSQL 16"
    And no decision is held back
