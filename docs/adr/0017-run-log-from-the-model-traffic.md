# ADR-0017: The run log is made from the model traffic, by the PII service and the sandbox service

- Status: accepted (maintainer decision, 2026-12-25, with the merge of [#97](https://github.com/pmkDev/agent-microbox-platform/pull/97); the source and the two forms are the spec's; the idle rule is narrower than the spec had it, which was corrected; which service records and who fetches from whom was decided with ticket [#56](https://github.com/pmkDev/agent-microbox-platform/issues/56))
- Date: 2026-12-25
- Spec: [Run log](../spec/repository-runs.md#run-log), [Following and ending a run](../spec/repository-runs.md#following-and-ending-a-run); builds on [ADR-0002](0002-model-path-forwarder-pii-service-key-proxy.md), [ADR-0014](0014-lite-mode-worker-calls-the-pii-service.md) and [ADR-0015](0015-versioned-run-interface.md)

## Context

The developer wants to see, while a run goes on and afterwards, which tools the agent called and what they gave. What the agent prints cannot be the source: it chooses what it prints, microbox discards it, and every agent prints something else.

Every model call of a run passes the same way in both modes: through the forwarder, or locally the Worker in its place, to the PII service and the key proxy. An agent that uses a tool because the model said so has both the call and its result in that traffic, in the one format every agent on the platform speaks, the Messages API.

Two forms of it are needed: as the agent saw it for the developer's machine, and pseudonymized for Langfuse.

## Decision

- **The PII service records.** It is the only component on the path that holds both forms, and holding them is its job already. Its record starts after it has authenticated the caller and read the run id that the forwarder set, so a run cannot write into another's log.
- **A tool call is one only when the model asked for it.** Tool calls, model messages and thinking are read from the answer to a model call, tool results and user messages from the request. What a request claims the model said before is compared with the record; what is not in it becomes the entry `altered_history`, never a tool call. So a tool call that an agent prints, or invents in the conversation it sends, does not appear as one.
- **The sandbox service fetches, numbers and stores.** It asks the PII service once a second (`POST /amp/v1/run-log`, with its own service account, which may do nothing else there) and appends the entries to the run's outputs. The other direction would need a way into the sandbox service for a pod, which [ADR-0015](0015-versioned-run-interface.md) rules out. The final status shows only once the log is complete.
- **One record for all sources.** An entry has a sequence number in the run and a type; `gap` names its source. Process starts ([#57](https://github.com/pmkDev/agent-microbox-platform/issues/57)) are added as entries of new types, which the [interface's rules](../run-interface.md#what-may-change-within-version-1) allow in version 1.
- **No record, no model call.** When the PII service cannot record a request, it refuses it and sends nothing on. What is stored counts as said in the same step, so a request that failed is still new when the agent sends it again.
- **No run takes the model path from the others.** The entries wait in the Redis that also holds the pseudonyms, without which no model call goes through. So a call reserves the room for what it says, and 512 KiB for the answer, before anything is stored, in one step for all open calls. A run has 16 MiB for what the sandbox service has not fetched yet (the agent may try again) and 64 MiB in all (it may not), and all runs together 192 MiB, half of Redis. What frees memory works in a full Redis too. When a run's log is complete, the sandbox service says so and the PII service forgets the run.
- **A log never ends short in silence.** Where entries are missing or can be, stands a `gap` that says why. A streamed answer reaches the agent before its entries are stored, so the PII service keeps them until they are, also when the agent hangs up. If it cannot store them by the end of the call, it does not end the call, and the sandbox service writes the `gap` for it when the run is over.
- **Langfuse gets a trace per run from the PII service**, one observation per model call, made of the pseudonymized request and of the answer before it is re-identified. The clear form is never handed to the code that makes traces. But the box can put text where the PII service passes it on unscanned, such as a thinking block in a user turn, and the model may come up with a name of its own. So every string of a trace goes through the detector, and what an entry holds only as JSON, altered history among it, is left out. A value found only there gets no pseudonym in the run.
- **Credentials.** The recorder sees bodies, never headers. What is shaped like an Anthropic key in a body is replaced before it is stored or traced.
- **The record is temporary where it is made.** It lies in the PII service's Redis, which writes nothing to disk, until the run has ended or for an hour after its last use, and what the sandbox service has fetched is removed. The log that stays is the run's output.
- **An agent that works quietly is not idle.** microbox ends a run whose command prints nothing for five minutes. In full mode a small loop runs beside the agent in the box and prints a dot, which microbox discards like all output, whenever a process of the agent has started, ended or used CPU time since the last look. An agent that does nothing at all still runs into the limit.

Rejected:
- What the agent prints, or its own transcript file: under the agent's control, and different for each agent.
- The forwarder as the recorder: it sees only the clear form, so Langfuse's form would need a second place; lite mode has none, so the recorder would exist twice; and it would hold the whole conversation in the run's pod.
- The key proxy: it holds the credential and must stay small ([ADR-0005](0005-rust-for-credential-path-components.md)), and it sees only pseudonyms.
- The PII service pushes to the sandbox service, or both share a volume: a way for a pod into the service that starts runs, or a second writer in the run store.
- Langfuse as the store of the log: it gets the pseudonymized form only, and it is optional.
- A dot every few seconds whatever the agent does: the idle limit would never end a stuck agent.

## Consequences

- The PII service now keeps clear text of runs for a while, besides the mapping that could always restore it. The same NetworkPolicy closes its Redis to everyone else.
- The sandbox service may read any run's record from the PII service. It starts the runs and stores their outputs, so it learns nothing new.
- The PII service has a third kind of caller and, with monitoring, a way to Langfuse's web server.
- What the log does not show, by its source:
  - whether and how the agent carried a tool call out, and what a program did (process starts are #57);
  - the result of a last tool call that the agent never sent back to the model;
  - what an agent does without the model asking for it;
  - images and documents that are not text, tool definitions, requests to count tokens, and requests refused before they are read.
- An agent can lie in a tool result. The log shows what the agent told the model, and says so.
- The limits in numbers are in [limits](../limits.md#run-log-limits).
