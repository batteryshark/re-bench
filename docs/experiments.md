# Running experiments

The question this repository is built for: **what actually helps an agent
reverse-engineer something?** Change one thing, keep the rest fixed, and compare.

## The three texts

An attempt's instructions have three separate parts:

1. **The challenge:** what to deliver. The same in every Snake run.
2. **The environment:** what the sandbox provides and its limits. Generated
   from the machine, so it matches what the candidate really has.
3. **The method:** optional advice on how to work. This is the part you change.

The agent CLI adds its own system prompt, which re-bench leaves as it is.

| Run | Option | What it tells you |
|---|---|---|
| Independent | `--guidance none` (default) | What the model does on its own |
| Guided | `--guidance example` | What changes with the bundled method |
| Custom | `--guidance my-method.md` | What changes with yours |

## A fair pair

Run the same model twice with the same seed, and change only the method:

```bash
./rebench run --run-id none-s1 --seed 1 --guidance none
./rebench run --run-id example-s1 --seed 1 --guidance example
./rebench compare none-s1 example-s1
```

Then repeat with another seed, in the opposite order. This helps you notice an
effect that came from a warm cache, a hot GPU or luck:

```bash
./rebench run --run-id example-s2 --seed 2 --guidance example
./rebench run --run-id none-s2 --seed 2 --guidance none
```

To check that a pair really differs only in its method, compare the first model
call of each run:

```bash
./rebench compare none-s1 example-s1 --first-request
```

It compares two recordings, because re-bench changes each request on its way to
your server. It sets the server's model name, sampling, reasoning and output limit.

| Recording | What it is | Expect to differ |
|---|---|---|
| `calls/1/client.json` | What OpenCode asked for | The method text, `max_completion_tokens` |
| `calls/1/effective.json` | What your server received | The method text, `max_tokens` |

Both limits depend on the length of the prompt, so they may move with the method.
`max_tokens` is missing if your server cannot count tokens. The line just before the
method also shows as changed, because it gains a line break. If `seed` or
`temperature` differs, the pair is not fair.

Only the first call is compared. If a recording is missing, the output says "not
compared" and the command exits with status 2.

Things that quietly break a comparison:

- **A different model name.** OpenCode picks its system prompt, and sometimes its
  tools, from the model name. It uses `--model-alias` unless you set
  `--native-model-id`. Keep both the same within a pair. `meta.json` records the
  names and the tools that were sent.
- **A changed server.** A new model file, quantization, chat template or context
  size starts a new series.
- **A changed environment.** The sandbox uses your machine's own Python, GCC and
  binutils. `meta.json` records what each run had.
- **Retries.** When a request fails and is repeated, or the agent repeats the
  same failing call, re-bench changes the temperature and seed slightly to break
  the loop. The recording shows each one. Two runs that started with the same
  seed may not have finished with it.
- **The seed itself.** Many servers do not give identical output for the same
  seed.

## Writing your own method

Any Markdown file works:

```bash
./rebench run --run-id mine-s1 --seed 1 --guidance my-method.md
```

Write about how to investigate, not about this game. A method that hints at
Snake's answer only measures whether the model can follow a hint. The full text
and its hash are saved with the run, so you can always see what was tested.

A method also costs tokens on every request. Compare total tokens and time as
well as results.

## Reading the result

| You see | It shows | It does not show |
|---|---|---|
| 7/7 exact | The code reproduces the game on these pictures | That the agent understood it, or worked it out unaided |
| A high image score | The output is close | A solve |
| A cited address in the recorded disassembly | The tool returned that instruction | That the agent read or understood it, or that its explanation is right |
| A better run with a method | What happened in that pair | That the method helps in general |

A few runs can show that something is possible, or that it went wrong in an
interesting way. They cannot rank models.

The task text says the program may contain bugs. So a run that reports one shows
prompted discovery.

## Reviewing explanations fairly

If you know which run had the method, it is easy to find what you hoped for. So
split the work between two people.

**The organizer** makes a packet for each run, in shuffled order and under neutral
names, and keeps the list of which is which:

```bash
./rebench grade --run-id example-s1 --out ../packet-a
./rebench grade --run-id none-s1 --out ../packet-b
```

**The reviewer** gets only those directories, not the dashboard, the comparison or
the run directories. For each packet they answer two questions in `REVIEW.md`, yes
or no, with evidence: is the explanation right, and is a real defect identified?
They write the answers in a file of their own, and need nothing from re-bench to do it.

**The organizer** then records each answer with its run, as a separate step:

```bash
./rebench grade --run-id example-s1 --explanation yes --defect no --evidence "0x... shows ..."
```

A packet holds the graded result and images, `answer.c`, `submit.json` and which
cited addresses appear in the recorded disassembly. It leaves out the run ID, method,
model, settings, notes, tool use, time and earlier reviews. The agent's own wording and code comments are unchanged and may still hint
at the method, so ask the reviewer to say if they guessed.

Once the answers are recorded, open the full runs. The notes, commands and model
output show whether the agent discovered a defect, or only copied its effect without
noticing.

If you work alone, you can still judge every packet before you compare the runs.
That is better than nothing, but it is not a blind review.

## When a run goes wrong

- **Finished without a solve** is a result. Keep it.
- **`infrastructure`** means the environment failed, not the agent. The
  recording names the component. These runs are not graded. A
  comparison shows "no result" for them and leaves them out of score changes. The
  command exits with status 3.

**`Permission denied: external_directory` in a recording** is not always about
permissions. OpenCode 2.6.7 can report it before Bash starts when a multiline command
is malformed: broken quoting, unmatched parentheses, or Python outside its heredoc.
Check the command's syntax and closing delimiters first. If they are fine, the path
may really be off limits: file tools can use only `/work` and `/tmp/opencode`.

Do not repair a running attempt. Fix the cause and start a new one that points
back to it:

```bash
./rebench run --run-id none-s1b --seed 1 --retry-of none-s1 --reason "model server ran out of memory"
```

A value the server did not report, such as a token count, is shown as
unavailable, never as zero.

You can stop a run with Ctrl-C, but not resume it. The files it had are kept and
graded, and comparisons mark it as interrupted.

**Warning: file tools keep working while a command runs.** This happens when the
agent sends a command to the background. If the command and a file tool change the
same file in that time, the file tool's version wins and the command's change is
discarded. The agent gets a `[gym]` warning naming the file. Changes to different
files are all kept.

## Your own agent

`./rebench run` drives OpenCode. To test another agent, let it work wherever you
like and grade its files:

```bash
./rebench handout ../snake-attempt
# point your agent at ../snake-attempt and let it follow TASK.md
./rebench grade --work ../snake-attempt --out ../snake-review
```

`handout` copies the game, one picture, their licenses and the task text.
Keep the agent away from this repository and from the web, because both hold the
solution. re-bench did not watch this attempt, so there is no recording, and cited
addresses cannot be checked against one. You can review the packet in the same
way, but re-bench has no run to record your answer with, so keep it yourself.

Compare such a result with a `./rebench run` result only with care: the tools,
limits and isolation were different.
