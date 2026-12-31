# What Elamness is for

The product requirements on one page: who it is for, what it must do, what it never does, and the order it is built in. [design.md](design.md) says how it is built.

## Product

One source-available tool to run, watch and review many coding agents, with any agent program and model, on the plans a person already pays for.

It is for one person on their own machines today. It is free for individuals and small teams and paid for by larger organizations ([LICENSE](../LICENSE)), needs no account and sends nothing anywhere: the agents it starts talk to their own vendors as they do when run by hand. It is early, and feedback from developers who try it decides what comes next.

## The problem

- **Review is the bottleneck.** From low to high AI adoption, the median time a pull request spends in review is up 441.5% across 22,000 developers ([Faros AI, 2026](https://www.faros.ai/blog/ai-engineers-faster-delivery-slower)).
- **Approving everything is not the fix.** Auto-approve raised attack success from 29.2% to 95.6% in a benchmark of coding agents ([HarnessSecurity-Bench](https://arxiv.org/abs/2610.07639)). People accept 93% of permission prompts anyway ([Anthropic, 2026](https://www.anthropic.com/engineering/claude-code-auto-mode)).
- **Agents that talk to each other do worse than agents with a clear handoff.** Agents working together scored about 30% lower than working alone ([CooperBench](https://arxiv.org/abs/2601.13295)).

## Who it is for

- **First:** one developer or ML engineer who runs several agents on their own machines.
- **Later:** a team that shares agents, review and budgets.

## It must

1. **Run any agent on the person's own login.** In a folder they name or a worktree of its own, with the model they pick, showing the plan limits the agent reports.
2. **Keep one inbox.** Everything that waits on the person is in one place.
3. **Let them review in place.** The diff of a run, the commands that ran outside the diff, then accept or send back with a note.
4. **Pair a worker with a judge.** A second agent, on any program and model, reads the worker's result and passes it or sends it back.
5. **Settle a plan before work starts.** A planner and a judge agree a written plan with a "done" list. Points they cannot settle go to the person.
6. **Do real work when allowed.** ssh, and anything else the agent can do, with rules the person saves once per folder.
7. **Finish a task by a check the person chooses.** Tests, a metric or a judge, with several attempts.
8. **Keep score per repository.** Which program and model passed, at what cost, and how often each judge agreed with the person.
9. **Run where the work is.** A laptop, another machine, a container or a cluster.
10. **Be reachable.** From the terminal, the web and a phone, with plug-ins built on existing standards.

## It never

- Reads, copies or forwards an agent vendor's login.
- Passes a flag that skips an agent's permission checks or its sandbox.
- Lets a judge answer a permission request, or accept, merge or push.
- Resells model usage.
- Moves anything one developer needs every day to a paid side.

## How it is built, in order

| Stage | What it adds | Done when | Status |
|---|---|---|---|
| 1. Core and agents | Claude Code and Codex on the person's logins, the event log, the inbox with approve-and-continue, a worktree per task, the API, `elam` | A real agent is refused, approved and carries on | Built: [milestone-0.md](milestone-0.md) |
| 2. Inbox and review | The diff and the commands of each run, accept, send back; the judge on the result; the judge loop on the plan; rules saved per folder and grants such as ssh; a web screen | A day's agent work without opening an agent's own terminal, and both judge directions run for real | Built, except a rule that lets Codex reach the network; Codex as a worker has run for real on macOS only: [milestone-1.md](milestone-1.md) |
| 3. Tasks and checks | A task with a check that says done; several attempts; the scorecard; more agents through the Agent Client Protocol; plans drafted apart by two models; a merge queue | A task finishes on its own when its check passes | Being built: the sandbox checks run in, a check on one conversation, the scorecard, several attempts at one task, and the merge queue (landing accepted work onto the person's branch, one at a time per repository) are built; see [milestone-2.md](milestone-2.md) |
| 4. Compute and safety | Other machines, containers and clusters; a sandbox around agents; budgets; pushes applied as checked steps | The same task runs on a laptop or a cluster, inside a sandbox | Not started |
| 5. Teams and plug-ins | A shared hub, organisation policy, single sign-on, audit export; plug-ins from other people | A second person shares the inbox | Not started |

## Not building

- An agent or a model of its own.
- A hosted service.
- A sandbox or a cluster launcher of its own, where an open one already exists.

## The risks that matter

- Agent programs change almost every week, so adapters break.
- A vendor can tighten what its login may be used for.
- A judge reads text the worker wrote, which can carry instructions. That is why a judge's pass is advice and a command check outranks it.
- A worker that may run any command runs as the person. Until stage 4 puts it in a sandbox, the rules a person grants are the only boundary.
