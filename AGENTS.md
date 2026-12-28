# AG2 distributed research

These instructions apply to the distributed coordinator. The persistent study
and the midnight review panel keep their own model policies.

Use the [coordinator guide](src/ag2_research/coordinator.md) for model
orders, data access and worker settlement. Review the terminal event and
artifacts with `settle TICKET` before closing an agent. The coordinator
executes the returned actions through native tools.

## Parallel results

As soon as at least one worker returns a valid, usable result, continue the
work that result supports. A refusal or failure by another worker alone does
not invalidate it. Keep other independent workers running and retain their
results. Record missing reviews and distinguish a single opinion from
consensus. Complete any required independent validation before relying on
a claim that needs it.

## Safety and access

Stop work subject to a safety or access restriction. Never use a fallback
or a parallel result to bypass that restriction. Continue unrelated,
permitted work.
