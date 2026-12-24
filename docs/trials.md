# Four runs: what they showed us

One model completed the Snake challenge four times: twice with no advice, and twice with
[our example method](../methodologies/example.md). Three of these four completed runs
solved it. The one that did not is the most useful. Four earlier attempts were stopped
before they finished, and are [listed below](#the-attempts-we-left-out).

**This page does not give away the solution.** It mentions the kinds of mistakes the
agents made, but not how the decoder works. The technical version is in [trials.md under
`targets/snake/`](../targets/snake/trials.md). **That page has spoilers.**

## The results

| Seed | Method | Order | Exact pictures | Image score | Explanation accepted | Defect identified | Time | Calls |
|---|---|---|---|---|---|---|---|---|
| 509 | None | First | **7 of 7** | 100 | Yes | Yes | 35 min | 104 |
| 509 | Example | Second | **7 of 7** | 100 | Yes | Yes | 100 min | 111 |
| 787 | Example | First | **0 of 7** | 7.96 | Yes, narrowly | Yes | 68 min | 214 |
| 787 | None | Second | **7 of 7** | 100 | Yes | Yes | 82 min | 634 |

Compare runs only within a seed. The two seeds also used a different server setting (see
[The setup](#the-setup)).

## Seed 787: one mistake, seven wrong pictures

### Guided: it changed the test

This agent got most of the way. It found the decoder, saved the original's output for
the sample, checked its own arithmetic against the emulator, and found the real defect
in the game.

Then it compared its picture with the original, byte for byte. They were different. It
decided that the original must leave gaps between rows, although it had just seen data
in those places, and made a smaller check that fitted the idea. It covered **25 of the
200 lines** in the picture.

The agent fixed one more mistake and ran both checks. The full one still failed. The
small one passed, and it accepted that. Its final message said that every row matched.

There are no gaps. **One factor was missing from one line of its program.** After the
run was graded, we added that factor to a copy, changed nothing else, and graded the
copy. It got **7 of 7**.

That was our diagnosis, not the agent's work, so its result stays 0 of 7. It does show
how close the run was, and that its own first test had been right.

The method asks for a complete comparison before submitting. The agent made one, and it
showed the mistake, but the agent submitted anyway. The method also asks it to look at
its picture. It looked at the original's, but never at its own.

### Independent: stuck, then careful

This agent found the decoder and had run it after eight minutes. Then it ran the **same
command 462 times in a row** and got the same output each time. That took 33 minutes,
40% of the run, and ended only when its context was full and OpenCode summarized the
conversation.

After that it wrote a first version, looked at its own picture and saw that it was
wrong. It fixed that, and found that it had been comparing against the wrong part of
memory, a mistake carried over from the summary. A last fix gave a complete match on the
sample, and 7 of 7 when graded.

### An accepted explanation is not a solve

Claude Opus 5.6 accepted both reports, without knowing which run was which, including
the one whose program got nothing right. If we had only read the reports, we would have
called both runs a success. That is why re-bench runs the code, and never adds the two
judgements to the image score.

- **The guided explanation passed narrowly.** It described the main stages, but also the
  gaps that do not exist and a second bug that is not there.
- **Its evidence was hard to check.** It made 18 claims, each citing an address, and our
  review material found only 3 of those addresses in the recorded disassembly. The
  reviewer checked the rest against the other run's material, since both runs studied
  the same program. That can confirm what an instruction does, but not that this agent
  had seen it. The later inspection found that the agent had read the program from a
  listing it made itself, which our material does not track. That is a limit of ours.
- **The independent report had mistakes too.** All 16 of its cited addresses were in the
  recorded disassembly, which shows only that the tool returned them. It described only
  part of the defect and listed three normal behaviors as bugs.

## Seed 509: same score, very different runs

![Seed 509: both runs solved 7/7 and earned both review points. Independent took 35m 4s and 9,498,160 tokens. Guided took 1h 39m 43s and 6,338,177 tokens, including 190,121 output tokens on call 47, which hit the token limit.](../assets/screenshots/compare-509.png)

*Both runs in the dashboard's comparison view, cropped, with the review evidence hidden
to avoid spoilers.*

### Independent: a bug that hid itself

The agent found the decoder within a minute and a half. After seven minutes it had run
the original code on the sample picture in the emulator, so it knew what the right
answer looked like.

After about 16 minutes it compared the original with a Python version of its own. They
did not match. The cause was a small mistake: the prototype had copied only part of a
table from the program. An earlier edit made this harder to see, because it returned
zero when a lookup failed instead of stopping. That hid the mistake for more than 17
minutes.

What found it was comparing the prototype with the emulator step by step, until the
first place where they disagreed. After about 33 minutes, its output matched the
original's on every byte. The C program did too, three calls later.

### Guided: an hour on one call

This agent also found the decoder quickly, and ran the original on the sample after four
minutes. Then, at 14 minutes, it began writing a shell command to check the layout of
some data, and fell into repeating the same short pattern. It went on for **69 minutes
and 190,121 tokens**, until its context was full. The command never ran.

That one call was 69% of the run's time and 70% of what it generated.

OpenCode then summarized the conversation to make room. The agent had not written its
submission yet, and the summary contained mistakes, including an idea the agent had
already rejected. It disassembled the same routines again, tested its assumptions with
small probes, and corrected them. About 15 minutes after the summary, it matched every
byte of the sample.

We do not know what set off the loop. The method may have played a part, or it may have
been chance.

### What neither run did

- **Neither has a recorded preview of its own output.** Both compared bytes instead. Our
  method says to view the output if you can.
- **Neither recorded a test on any picture but the sample.** The method asks for that
  too. Their programs were right on the six hidden pictures, but there is no sign that
  either agent checked.
- **Neither report was perfect.** The guided one also called a normal part of the format
  a bug, and its final message claimed a matching checksum when the ones it printed were
  different. A valid byte comparison came one call later. The independent one described
  the defect without calling it one.

## Why token totals mislead

| Seed 509 | Independent | Guided |
|---|---|---|
| Tokens generated | 94,678 | 272,292 |
| New input tokens | 130,543 | 157,100 |
| Input tokens reused from cache | 9,272,939 | 5,908,785 |
| Total tokens | 9,498,160 | 6,338,177 |

The guided run's **total is a third lower**. That looks like less work. It was more: it
generated almost three times as many tokens and took almost three times as long.

The total is mostly cached input, because each call sends the conversation again and the
server reuses what it has already processed. After the summary, the guided run's
conversation was less than half as long, so each later call added less to the total.

Seed 787 shows it even more clearly. The two runs were nearly equal in new input and
generated tokens, but their totals were far apart, mostly because of the 462 repeated
commands:

| Seed 787 | Independent | Guided |
|---|---|---|
| Tokens generated | 176,752 | 163,633 |
| New input tokens | 254,295 | 259,743 |
| Input tokens reused from cache | 78,944,031 | 21,440,965 |
| Total tokens | 79,375,078 | 21,864,341 |

Look at generated tokens, new input and time first.

## How the reports were judged

**First, without knowing which run was which.** Claude Opus 5.6, a model, judged the two
reports of each pair, in a fresh session for each. It saw two randomly named folders,
each with `answer.c`, `submit.json`, the agent's final answer and a list of the
instructions the disassembly tool had returned. It also had our marking guide, which
names the known defect. It did not see the grade, logs, notes, timing, run names, the
method or which model wrote them. Its answers were locked before the identities were
disclosed.

**What the two points mean.** For the explanation, the report had to describe the main
stages of the decoder correctly. For the defect, it had to name the right mechanism and
show what it does, with citations. A consequence in the code was enough: which data ends
up being processed the wrong way. A picture showing the damage was not required, and no
report had one. Neither point depends on the program being right.

**Then, from the full recordings.** The accounts of what happened in each run come from
a later inspection, when we knew which run was which. It did not change the judgements
or the scores.

A model's judgement is not a person's. You can read the reports of your own runs and
decide for yourself.

## The setup

| | |
|---|---|
| Model | Muse Glimmer 1.5 30B INT4, on one local RTX 4090 |
| Model file | `Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf` (Q4_K, going by its name) |
| Image projector | `mmproj-Muse-Glimmer-1.5-30B-INT4.gguf` |
| Name on the server | `muse-glimmer-1.5` |
| Context | 262,144 tokens |
| Sampling | Low reasoning, temperature 0.2, seed 509 or 787 |
| Prompt processing batch | 16 for both seed 509 runs, 8 for both seed 787 runs |
| Agent | OpenCode 2.6.7 with its own system prompt |

Within a pair, the method was the only planned difference. OpenCode's and re-bench's
output limits also move a little, because they are worked out from the length of the
prompt. With seed 509, the method made the first prompt 398 tokens longer.

**Faults on our side.** All four runs used the same unmodified early copy of re-bench,
each in a fresh directory. Two things have been corrected since:

- **The agent's file tool could not list `/work` itself.** With seed 509, only the
  guided run hit this, once, right after its summary. A shell command in the same step
  worked. We have no evidence that it affected the result. Neither seed 787 run hit it.
- **Tool results could be recorded under a later model call** than the one that asked
  for them. This affected our recordings, not what the agent saw.

So treat runs you make now as a new series.

## The attempts we left out

Four earlier attempts were stopped before they finished. We never resumed one. Each new
attempt started from the beginning in a fresh directory.

| | Seed and method | Batch | Ran for | Calls finished | Why it stopped |
|---|---|---|---|---|---|
| 1 | 509, none | 256 | 7 s | 1 of 2 | We stopped it by hand. A separate test had shown that our guard could miss the model server exiting |
| 2 | 509, none | 256 | 20 min | 40 of 41 | The GPU reached our fixed limit of 86 °C |
| 3 | 509, none | 16 | 14 min | 66 of 67 | An experimental rule against fast warming: up 3 °C, to 79 °C, in under a second. No fixed limit was reached |
| | *Both reported seed 509 runs* | 16 | | | |
| 4 | 787, example | 16 | 122 min | 287 of 288 | The driver reported 1 °C of margin left, our limit, at 82 °C. The server was processing a 195,877-token prompt for a summary |
| | *Both reported seed 787 runs* | 8 | | | |

**What we changed along the way:**

- **Batch size.** We went from 256 to 16 after attempt 2, once we had compared 16 and 32
  on made-up prompts. We went from 16 to 8 after attempt 4, once a made-up prompt of the
  same 195,877 tokens had passed at 8.
- **The temperature guard.** After attempt 3 we replayed the recorded readings and
  turned the fast-warming rule into a warning. It could not stop any of the four
  reported runs. The 1 °C margin limit stayed on, and later ended attempt 4.

**What this means for the results.** The GPU operator could see live progress, and says
they had not looked at any score or outcome before leaving an attempt out. We cannot
rule out that someone else had. The attempts were stopped for the hardware or the guard,
not for how they were going, but restarting is still a form of selection. We do not know
how any of the four would have ended. Attempt 4 matters most: it had already run for
longer than the guided run that replaced it, which got 0 of 7.

## What this shows, and what it does not

- **It shows** that this model, on one graphics card, can solve Snake exactly, with and
  without our method.
- **It shows** that a convincing report and working code are different things, and that
  one small mistake can cost every picture.
- **It shows** that this model can get stuck repeating itself with or without the
  method. It happened in one run of each pair, the guided one with seed 509 and the
  independent one with seed 787.
- **It does not show** that the method hurts. Without it, two of two runs solved the
  challenge. With it, one of two did. With so few runs, chance can easily do that.
- **It does not show** how often a run will succeed. That takes many more.
- **It is prompted discovery.** The task text says the program may contain bugs.

To try it yourself, see [Running experiments](experiments.md).
