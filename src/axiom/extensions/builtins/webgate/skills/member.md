# SKILL: gate.member

**Owner:** `axi gate member` · invocable through SkillRegistry (ADR-056)
**Kind:** skill (function-backed)
**Status:** active

## What this skill does

Adds a person to a site, removes them, or lists memberships.

- `axi gate member add ana@site --site guest-loop --role contributor`
- `axi gate member remove ana@site --site guest-loop`
- `axi gate member list --site guest-loop`

A person may be a member of several sites and acts in one at a time (ADR-130
section 5). A membership names the roles the person holds at that site; roles
held at one site say nothing at another. The person switches from the site menu
and is never made to sign in again.

## Safety

Removing a membership ends the person's sessions in that site on the next request
and touches nothing else. The record is kept with the time it was revoked.
Refuses roles the node does not define, and refuses the owner's grant, which is
not a role held at one site. Never touches passwords or keys.
