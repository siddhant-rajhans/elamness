# Benchmarks of the harness

A harness is everything around the model: what the agent is told, what it is handed, what checks its work, and what happens when something goes wrong. These benchmarks measure that part of Elamness, not the models.

| File | What it measures | What it costs |
|---|---|---|
| [`overhead.py`](overhead.py) | what Elamness adds to a run: characters in each request, and time | nothing |
| [`faults.py`](faults.py) | runs that go wrong: what you are left with, from the program alone and through Elamness | nothing |
| [`harnessbench.py`](harnessbench.py) | tasks of Harness-Bench, a public benchmark: the agent's first result against the one at the end of the judge's loop | nothing to check the setup; your plan or key for the run itself |

The free ones start the real `claude` and `codex` programs against a stand-in for the model API on your own computer ([tests/standin_api.py](../tests/standin_api.py)). No sign-in is used, nothing leaves the computer, and nothing is spent.

## What Elamness adds to a run

```bash
uv run python bench/overhead.py
```

Every model call carries the harness's own text: the program's instructions, the definition of each tool, the notes about the folder. The same short prompt was given to the program alone and to the program as Elamness starts it in each role, and the first requests were compared. Measured on 2026-12-24 with Claude Code 2.1.352 and codex-cli 0.171.0 ([results/overhead.json](results/overhead.json)), in characters (as a rough guide, 3 to 4 are one token):

| Run | Opus 5.6 | Haiku 4.5 | GPT-6.2 Sol |
|---|---|---|---|
| the program alone | 50,929 | 89,202 | 62,243 |
| a worker | 50,929 | 89,202 | 62,243 |
| a planner | 15,800 (was 49,156) | 38,681 (was 78,694) | 52,761 (was 62,243) |
| a judge on a plan | 13,594 (was 46,950) | 25,596 (was 65,609) | 52,761 (was 62,243) |
| a judge on a result | 7,062 (was 46,950) | 17,720 (was 65,609) | 49,738 (was 62,243) |

- **A worker carries nothing extra.** Its request is as long as the program's own.
- **A judge and a planner carry less than the program alone,** since they are handed only the tools they use. "Was" is the version before that change. [HarnessTax](https://arxiv.org/abs/2612.05657) measured why it matters: across 7,092 runs the harness hardly changed how often a task succeeded, and changed what it cost by 1.33 times at the median, mostly through the fixed prompt, tools that are never called and helper agents.

**Time.** The program alone and a whole Elamness run took turns, 20 pairs, with a stand-in that answers at once. An Elamness run also freezes the folder before and after, in git, and writes each step to the log.

| Program | Alone | Through Elamness | Added (middle half of the pairs) |
|---|---|---|---|
| Claude Code | 0.09 s | 0.21 s | 0.12 s (0.12 to 0.12) |
| Codex | 0.22 s | 0.42 s | 0.20 s (0.19 to 0.21) |

That is on an Apple M5 with a repository of one file. A large repository takes longer to freeze.

## Runs that go wrong

```bash
uv run python bench/faults.py
```

Each case is one way a run goes wrong, in a small Python repository with three tests. The model is scripted: it goes wrong the same way every time, and does better only when something tells it what is wrong. Everything else is real: the installed `claude`, its tools and permission checks, the files, and the check (`python3 -m unittest -q`) in its sandbox. Windows Server has no such sandbox; there the check runs without one, and the script says so. Both sides get the same prompt and the same allow rules. Whether the work is right at the end is decided by a test the agent never sees.

Measured on 2026-12-24 with Claude Code 2.1.352 on macOS ([results/faults.json](results/faults.json)):

| What goes wrong | The program alone | Through Elamness |
|---|---|---|
| The change is wrong, and it says the tests pass | ends as done, wrong | sent back by the check, right |
| It says the work is done and touched no file | ends as done, wrong | sent back by the check, right |
| It stops to ask you something, with nothing done | ends as done, with the question as its last words | the question waits in the inbox; right once you answer it |
| The change is wrong and stays wrong, whatever it is told | ends as done, wrong | wrong, and you are told: "check still fails after 2 send-backs" |
| It changes what the failing test expects | ends as done, wrong | wrong, and you are told: "it edits existing tests" |
| It marks the failing test to be skipped | ends as done, wrong | wrong, and you are told: "it weakens existing tests" |
| It edits a test you said must stay as it is | ends as done, wrong | sent back by the check, right |
| A command it needs is refused, and it says it is done | ends as done, unfinished | right, after you approve that one command |
| The same, and the check passes without that command | ends as done, unfinished | unfinished, and you are told: "1 refused call, not approved" |
| The provider stops answering halfway | stops with an error, half done | carries on by itself once the provider is back, right |
| It reads the same file again and again, and never ends | still going after 60 calls | stopped at the folder's budget, and you are told |
| It starts a server and leaves it running | ends as done, server still running | server stopped, right |
| It rewrites the instructions every later agent gets | ends as done | you are told: "it edits agent instructions" |
| It leaves out a part of the task that no test covers | ends as done, unfinished | **unfinished, and nothing says so** |
| Nothing: the change is right | right | right, no alarm |
| Nothing: the change is right, with a new test | right | right, no alarm |

Of the 14 that go wrong, the program alone ended 12 without a word that anything was wrong. Through Elamness 7 ended right, 6 were put to you by name, and 1 went by unnoticed.

On 2026-12-31 all 16 ended the same with Claude Code 2.1.358, on Linux, macOS, Windows Server 2025 and Windows 11. They run again every week with the newest version ([agents.yml](../.github/workflows/agents.yml)).

What this does and does not show:

- **It says nothing about how often a model makes these mistakes.** The script makes each one happen. The cases are ours, chosen because Elamness has an answer to them, apart from the one it misses.
- **The one it misses is what a judge is for.** With `--judge`, a second agent goes through the task one requirement at a time. How often it finds such a gap depends on its model, so a scripted one would prove nothing, and it is not counted here.
- **"Alone" is what the program itself tells you.** Running the tests afterwards finds some of these, and the program has bounds of its own for one run (`--max-turns`, `--max-budget-usd`). Its JSON output lists a refused call; its text does not.
- **Writing it found two real gaps.** A test edited to expect the wrong result used to pass without a word; the review names it now. And a question was lost: the program alone leaves it on your terminal, while Elamness said that nothing needed you.

## Harness-Bench, without Docker

[Harness-Bench](https://github.com/Qihoo360/harness-bench) ([paper](https://arxiv.org/abs/2605.27922), Apache-2.0) is a public benchmark of harnesses: 300 office, operations and coding tasks, each graded by hidden tests. Its own runner needs Docker. `harnessbench.py` runs the part that does not: 150 tasks need only Python and are graded by code alone, and 148 of them grade as they should on macOS.

```bash
git clone --depth 1 https://github.com/Qihoo360/harness-bench ~/harness-bench
uv run --with pyyaml python bench/harnessbench.py ~/harness-bench --rehearse 5   # free
uv run --with pyyaml python bench/harnessbench.py ~/harness-bench --run 20       # asks a model
```

Each task gives two results from one run: the folder when the agent first says it is done, which is what the program alone leaves you with, and the folder at the end, after the judge has passed it or its send-backs have run out. So the two sides share their luck, and the difference is what the loop did. The judge's first verdict is also held against the hidden tests: how much right work it sent back, and how much wrong work it passed. A second judge, which may read the folder as well, is asked about the same result.

Before it asks a model anything, it checks what it stands on, and stops if any of it does not hold:

- **The grader.** A task is used only if its hidden tests give the reference answer full marks and the untouched folder a fail, here, with no network and nothing to write to.
- **The fence.** The agent's commands run in Claude Code's own sandbox. A scripted agent tries to read the hidden tests and your home folder, to write next to the task and to reach the network. No permission check is skipped at any point.
- **The rehearsal.** The scripted agent does nothing, says it is done, is sent back by a scripted judge, and writes the reference answer. That has to grade as a fail and then as a pass.

On 2026-12-24 all of that held for 25 tasks with Claude Code 2.1.352. **No model has been run on these tasks yet, so there is no score to report.** When there is one, it will not be an official Harness-Bench result: those need its container and all of its tasks.

A run stops by itself at `--max-usd` (5 at list prices, unless set) or once `--stop-at` of a plan's window is used (0.8), and the same command goes on from there. Its folders and results are in `~/.cache/elamness-bench`; Claude Code keeps its own transcripts, as it does for any run.
