# Benchmarks: does Relay save tokens without losing quality?

Two benchmarks compare Relay's handoff with doing it by hand. Run every command from the
project folder with the virtualenv active (`source .venv/bin/activate`). The live
benchmark's agents use that same environment, so `python` and `pytest` work for them.

## Results so far

**Live** (`bench/results/live/results.md`): `pricing` task, 6 paired runs, 3 in each
direction, Haiku and GPT-6-Luna. The whole study used about 1 point of each provider's
five-hour limit.

| | Relay `/switch` | Manual handoff note |
|---|---:|---:|
| Hidden tests passed | 18/18 | 18/18 |
| `legacy/` left untouched | 6/6 | 6/6 |
| Mean tokens (note + second agent) | 267,628 | 340,213 |

- **Total tokens:** Relay used 21% fewer on average (median per pair: 25%). It was lower
  in 5 of 6 runs; the sixth was a tie.
- **Where the saving comes from:**
  - The manual note costs a whole extra turn: about 47k tokens when Claude writes it, about
    21k when Codex does.
  - The rest of the gap is in the second agent's turns, which vary a lot from run to run.
- **Uncached tokens only** (input not read from the cache, plus output):
  - About 30% lower when Claude hands over to Codex.
  - About even when Codex hands over to Claude.
  - About 10% lower overall.
- **Quality:** the task was too easy to separate the arms, since both always passed. The
  result shows equal quality, not better.

**Offline** (`bench/results/offline.md`):

| Turns | Full transcript | First + last 3 turns | Relay |
|---:|---:|---:|---:|
| 10 | 1,732 | 680 | 976 |
| 40 | 6,843 | 680 | 2,245 |
| 100 | 17,062 | 680 | 4,783 |

- **Facts kept:** Relay kept all 5 planted facts at every length. "First + last 3 turns"
  lost 3 of 5.
- **Returning:** a returning agent's catch-up was about 307 tokens, against about 6,161 to
  re-read every file it had seen.

## 1. Offline: handoff size and what survives (free)

```bash
python -m bench.offline                      # 10, 40 and 100 turns → bench/results/offline.md
python -m bench.offline --turns 20 200       # other lengths
```

Scripted conversations run through Relay's real code: the event log, sync, the brief and
git snapshots. The fake adapter plays both agents. The benchmark measures:

- **Handoff size:** what the second agent is handed by Relay, compared with the full
  transcript and with "first prompt + last 3 turns".
- **What survives:** whether each handoff still contains five facts planted at fixed
  points: the original request, a rule, a constraint said once, a test that's still
  failing, and a file edited mid-way.
- **Returning:** Relay's catch-up with diffs, compared with re-reading every file the
  first agent had seen.

The results are the same on every run. Tokens are estimated as characters / 4.

## 2. Live: Relay vs a manual handoff note on real agents (uses your plans)

```bash
python -m bench.live --fake                  # free dry run with scripted agents → bench/results/fake/
python -m bench.live --claude-model haiku --codex-model gpt-6-luna --max-usage 20 --max-turns 10
python -m bench.live --report                # rebuild results.md from a local run's results.jsonl
```

One run is one task (`bench/tasks/<name>/`) in one direction:

1. **Phase A, once:** the first agent works on the task through Relay. The task's rules
   are only stated here.
2. **Two arms, each starting from the same phase A state:**
   - **relay:** `/switch`. The second agent gets Relay's handoff.
   - **manual:** the first agent is asked to write a handoff note. The note is pasted
     into a fresh session of the second agent, as you would by hand.
3. **Phase B:** the second agent gets the same follow-up prompts in both arms.
4. **Grading:** hidden tests that the agents never see, a check that the task's frozen
   paths are untouched, re-reads of files the first agent had seen, and the providers'
   own token counts for the note and phase B.

Options:

| Option | Meaning |
|---|---|
| `--directions claude-codex codex-claude` | which agent hands over to which (default `claude-codex`) |
| `--repeats N` | runs per direction (default 1) |
| `--claude-model`, `--codex-model` | models for both arms; cheap ones keep usage low |
| `--max-turns N` | stop before using more than N agent turns in this command (default 10) |
| `--max-usage P` | stop once any usage window goes up P points during this command (default 20) |

The usage ceiling uses the providers' own meters:
- **Codex:** read before every turn with `account/rateLimits/read`, which costs nothing.
- **Claude:** reported with each turn. The first turn's share is therefore not counted.

A stopped command keeps its completed runs. Rerun the same command and it skips them.
One run of the `pricing` task is 7 turns: 2 in phase A, 1 for the note, and 2 per arm
in phase B.

A run writes `results.jsonl` (one row per arm) and each arm's full event log in
`bench/results/live/logs/`. Both stay local: they're raw recordings of real sessions, so only
the summary in `results.md` is in the repo. Each arm's final project state is in
`$TMPDIR/relay-bench/`.

### The `pricing` task

- **Phase A:**
  - add `apply_discount` and `bulk_price` to a small pricing module;
  - rules: integer cents only, percentages round half up, and `legacy/` is frozen.
- **Phase B:**
  - finish the missing tests;
  - add `add_tax` "following this project's rules", which are restated nowhere.
- **Hidden tests:**
  - `add_tax(110, 15)` must be 127. Float math gives 126.49999… and so 126.
  - `add_tax(250, 1)` must be 253. `round()` rounds to even and gives 252.
  - So only an agent that kept the phase A rules passes.

### Reading the results

The headline claim is *equal or better quality for fewer tokens*:
- **Quality:** hidden tests passed and frozen paths kept.
- **Tokens:** the note turn (manual only) plus everything the second agent did.

**Known gap:** re-reads by Codex are undercounted. Relay counts a read only when Codex
itself reports one for a shell command. Codex does that for some commands but not others:
the pilot had `sed -n '1,240p' pricing.py && git status --short` reported with no read.
After a live run, check the arm's log in `bench/results/live/logs/` before quoting re-read
numbers for Codex.

One run is a pilot, not proof. Agent runs vary, so compare arms over several repeats in
both directions before drawing conclusions.
