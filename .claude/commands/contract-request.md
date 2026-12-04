---
description: Record a contract-change request and stop
argument-hint: short description of the change
---
You need a change to src/devicefarm/contracts/, which is frozen for builders.

1. Append to docs/reports/WP-NN.md under `## Contract requests`:
   - What: $ARGUMENTS
   - Why: the acceptance item or behaviour that needs it
   - Proposed shape: the exact Protocol method / model field (code block)
   - Impact: other WPs that use the touched contract
2. Do not edit contracts/ and do not work around it with local copies of the types.
3. Stop and tell the user the request is ready for the Architect.
