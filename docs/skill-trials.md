# Does a skill help?

A skill is a folder of instructions somebody wrote for a coding agent. Its `SKILL.md` says what it is for, and Claude Code and Codex open it when a task fits. Installing one takes a moment. Whether it makes the agent's work better in your project is a guess: of 98 public coding skills measured in one study, 92 made no difference that could be told from luck, a few helped and a few did harm ([SWE-Skills-Bench](https://arxiv.org/abs/2603.15401)).

A trial finds out on your own work. It takes tasks you gave an agent before, runs each of them again a few times with the skill and a few times without it, and lets each task's own check say which runs pass. Then it says whether the difference is one to rely on.

## What you need

- **Past tasks with a check.** Conversations in the project that you started with `--check`, or with a test command on the web screen. Elamness keeps the folder as it was when each began, so it can go back there. It deletes that 30 days after you are done with a conversation; `elam copies keep DAYS` changes the 30.
- **A skill:** its folder, or the name of one that the project or your agent already has.
- **Claude Code or Codex,** as for any run.

## Try one

The output on this page is from the real Claude Code with a script in the place of its model, so it cost nothing. It shows what a trial says, and nothing about a real skill. Paths are shortened.

What the project has to try a skill on:

```bash
elam trial tasks -C ~/code/shop
```

```text
SESSION           SOLVED IN  AGE  CHECK                   PROMPT
ses_da8ed398e8a7  2 tries    9s   python3 -m unittest -q  Shipping should be free for parcels under 100 grams. Weig...
ses_bda7103c0bac  2 tries    12s  python3 -m unittest -q  One pear shows as '1 x pear'. Leave the count out when it...
ses_97359292bcf8  2 tries    16s  python3 -m unittest -q  The total of an empty cart fails with a ValueError. Make ...

try a skill on them: elam trial run SKILL
```

Tasks that took more than one try come first: there a run can go either way, so a skill has something to change. Get the trial ready:

```bash
elam trial run ~/skills/test-first -C ~/code/shop
```

```text
skill test-first: looking for 3 past tasks in ~/code/shop whose check can tell a good run from a bad one
task 1 can be used: checked with test_cart.py from the work that passed
task 2 can be used: checked with test_cart.py from the work that passed
task 3 can be used: checked with test_cart.py from the work that passed
ready: 3 runs of each task on each side

try the skill test-first: 18 runs of 3 past tasks
  Each task runs 3 times with the skill and 3 times without it, by claude (claude-sonnet-5-6), 2 at once, each in a fresh copy of the folder as it was. The task's own check says which runs pass.
  About $2.07 at API prices, going by what the past runs were reported to cost. Once the runs have cost twice that, it asks before the next one. About 17s in all.
  If all 9 runs with it pass, it counts as a help when at most 4 of the 9 without it do.
  ...

  elam trial start trl_8d356f741811
  elam trial cancel trl_8d356f741811   (nothing has been spent)
```

No agent has run yet. So far Elamness only tried each task's check in clean copies: it has to fail on the folder as it was before the work, and pass on the work that passed then. Otherwise it could not tell a good run from a bad one, and the next past task is looked at instead.

Your yes starts the runs:

```bash
elam trial start trl_8d3
```

```text
started
task 1 without the skill, run 1: failed
task 1 with the skill, run 1: passed
...
ended: helped

the skill test-first helped: 8 of 9 runs passed with it, 1 of 9 without it
  Luck alone would give a difference this large about 1 time in 250.
  task 1: Shipping should be free for parcels under 100 grams. Weights are in kilograms: 2 of 3 with it, 0 of 3 without it
  task 2: One pear shows as '1 x pear'. Leave the count out when it is 1: 3 of 3 with it, 1 of 3 without it
  task 3: The total of an empty cart fails with a ValueError. Make it 0, and add a test...: 3 of 3 with it, 0 of 3 without it
  The agent opened the skill in 9 of 9 runs.
  A run took 2s with it and 2s without it, on average.
  A run cost $0.1440 with it and $0.1152 without it at API prices, on average, as reported by the agent.
```

You can close the terminal: the daemon goes on, and the result waits in your inbox. A table of every run follows it, and `elam show SESSION` and `elam diff SESSION` open one.

**On the web screen** it is **Evals**, then **Try a skill**. What a trial would take waits in the inbox with a button to start it, and its page shows every run as it ends. **Try it again** on the page of one that is over opens the form with all that it was asked for, so that a missing setup command is all there is to type.

| Option of `elam trial run` | |
|---|---|
| `--from SESSION` | use this past task; repeat it for more. Without it, those that say most are taken |
| `--tasks N`, `--times N` | how many past tasks (3), and how often each runs on each side (3) |
| `--setup "npm ci"` | a command that gets a fresh copy ready, before anything else happens in it |
| `--agent codex:MODEL` | another agent or model than the one that did the newest of the tasks |
| `--allow RULE` | something more the agent may do without asking, on both sides |
| `--minutes N` | how long a run may take: three times what the past one took, and at least 15, if you do not say |
| `-y` | start without asking once it is ready |

## What the answer means

- **helped** or **hurt:** with the skill more runs passed, or fewer, and luck alone would seldom give such a difference: less than 1 time in 20.
- **made no difference to rely on:** what was seen could well be luck. That does not show the skill does nothing. A small effect takes more runs to see.
- **could not be tried:** no past task's check could tell good work from none, or the two sides could not be kept apart. It says which.

How many runs it takes to see something:

| Past tasks, times each | Runs | If all runs with the skill pass, it helped when without it at most |
|---|---|---|
| 1, 4 times | 8 | none of 4 pass |
| 2, 3 times | 12 | 1 of 6 |
| 3, 3 times | 18 | 4 of 9 |
| 5, 3 times | 30 | 9 of 15 |
| 10, 3 times | 60 | 24 of 30 |

Each task is compared with itself only, by Fisher's exact test, so an easy task that passes on both sides says nothing for either. A trial ends early once the runs that are left could no longer make a difference that counts. One that you stop gives no answer: whoever stops when they like what they see finds a difference in luck soon enough.

## What each run gets

- **A copy of the project as it was** when the task began, with its history up to then and none of what came later. It is deleted after the run; the run's diff stays. Your folder is not touched.
- **What the past task had by its end:** the same words, the same check, the same rules and variables.
- **One try.** A run asks you nothing and is not sent back. It passed or it did not.
- **The skill, on one side.** Claude Code gets it from a folder beside the project. For Codex it lies in the copy, where git does not see it. A skill of that name which the project has itself is taken out of the copies of both sides.
- **The tests of the work that passed, for its check.** Often the check passes before any work is done, because the test for it came with the work. Then the test files of the work that passed are put in place once the agent has ended, before the check runs.

A copy has no installed packages and nothing else that git ignores, such as `.env`. Where the check needs them, give the command that installs them: `--setup "npm ci"`, `--setup "uv sync"`. It runs in Elamness's sandbox, with the network. What npm, pip or uv fetched for one copy is there for the next. On 31 December 2026 trials with `npm ci`, `pip install` and `uv pip install` went through on macOS, Ubuntu and Windows 11, with real downloads; Yarn, pnpm, Poetry, Gradle and Maven have not been tried.

## What it takes

- **Money or plan.** Before you say yes it says what the past runs cost and took. On your own sign-in the runs come off your plan. A skill can make runs dearer than that: once they have cost twice what it said, it starts no more and asks you first.
- **Your plan stays usable, and so does your computer.** Two runs go at once and their checks one at a time, and a place for an agent and for a check of your own is always left. Once 80% of a window of your plan is used no more are started: the trial waits until the window starts again, or until you say go on. The folder's budget holds as for every run.
- **Nobody has to watch.** When the agent's provider stops a run, it is made again, for that says nothing about the skill. After a restart of the daemon the trial goes on where it was. Where it cannot go on by itself, it waits in your inbox and says why.

The runs do not count in Evals, where your own work does, and what they cost is in Insights.

## A skill can bring more than words

`allowed-tools` in a `SKILL.md` lets the agent use tools without asking, and `hooks` are commands its program runs by itself. The runs get the skill without both, and the trial says so before you start it. If the skill needs a tool, allow it on both sides with `--allow`. Commands that Claude Code runs as it opens the skill are listed too.

Beyond that a skill is text that an agent follows, within the rules the task had. Read one you do not know before you try it.

One that is installed for all your projects works with Claude Code: it is told to leave the skill out of the runs without it. Codex has no such switch, so a trial asks you to move the skill away while it runs.

## What it does not show

- **Other work.** The answer is about these tasks, this agent and this model.
- **More than the check sees.** A run that passes can still be code you would not accept.
- **That the description works,** if the agent never opened the skill. A trial cannot make it. It says in how many runs the agent did, and "in none" means that the skill as it is written changes nothing here.
- **What it does on all your work.** The tasks taken first are those that an agent solved after more than one try. On easier ones a skill has less to add.
