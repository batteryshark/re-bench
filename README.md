# re-bench

**A reverse-engineering workbench for AI agents.**

Give your models real reverse-engineering problems. Watch them investigate unfamiliar binaries, develop hypotheses, execute original code, and reconstruct working implementations.

Compare models, agent harnesses, tools, and methodologies to discover what actually improves their ability to do the work.

<img src="assets/brand/banner.png" alt="A brass magnifying loupe over a trail of blank cells reveals a green and amber pixel snake.">

## The first challenge

Snake is an original DOS game, written for this repository. It keeps its pictures in a format nobody has documented, because we made it up. The agent gets the game, one picture, a disassembler and an emulator. It has to find the decoder, work out what it does, and write a C program that produces the same pixels.

![The Snake game: title, how to play, a game in progress, game over, and the exit message](targets/snake/screens.png)

The original program settles whether the answer is right. The grader runs the game's own decoder on seven pictures, six of which the agent never saw, and compares every byte.

Close does not count. One of our test submissions has a single small rounding error. Its pictures look perfect and it scores 97 out of 100 for image similarity, but only one of the seven is exact. That is **not solved**. An agent that trusts its eyes stops there. One that checks its work against the original code finds the difference.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/demo-dark.png">
  <img src="assets/screenshots/demo-light.png" alt="The dashboard on a scripted recording of that flawed submission. 1 of 7 cases is exact and the image score is 97.19. The expected and submitted title pictures look the same, but 6,929 pixels differ.">
</picture>

*The dashboard showing that submission (`NEAR_MISS`). This is a scripted recording, not a model's work.*

## What four real runs showed

Muse Glimmer 1.5 30B INT4, on a single RTX 4090, completed Snake four times: twice with no advice, and twice with [our example method](methodologies/example.md).

| Seed | Method | Exact pictures | Explanation accepted | Time |
|---|---|---|---|---|
| 509 | None | **7 of 7** | Yes | 35 min |
| 509 | Example | **7 of 7** | Yes | 100 min |
| 787 | None | **7 of 7** | Yes | 82 min |
| 787 | Example | **0 of 7** | Yes, narrowly | 68 min |

**One missing factor cost all seven pictures.** The run in the last row understood most of the decoder, found a real defect in the game, and wrote an explanation that was accepted by Claude Opus 5.6, another model, which judged the reports without knowing which run was which. Its own byte-for-byte test kept saying the picture was wrong. It explained the difference away, trusted a smaller test that covered 25 of 200 lines, and submitted. After grading, we added one missing factor to one line of a copy, and the copy got 7 of 7. The run's result stays 0 of 7.

![Guided seed 787: the submitted title image is a thin strip above a black field. The dashboard shows the expected image, submitted pixels and 16× difference. 63,670 of 64,000 title pixels differ. Overall: 0/7 exact, 7.96/100 similarity.](assets/screenshots/reconstruction-787.png)

*That run in the dashboard. These scores come only from the program's output. The review of its explanation is separate and does not change them.*

**A good explanation is not a solution.** If we had only read that report, we would have called the run a success.

**The same score can hide a very different run.** Both seed 509 runs were perfect. One of them spent 69 minutes writing a single shell command that never ended and never ran, then recovered and still solved it. Its token total was lower, although it generated almost three times as many tokens.

Four completed runs cannot tell you whether our method helps or hurts, and we do not claim either. [The full account](docs/trials.md) covers the setup, how the reports were judged, the attempts that were stopped early and the faults on our side.

## Try it without a model

You need Linux on x86-64, Python 3.11 or newer, and a few standard packages. On Debian 13:

```bash
sudo apt update
sudo apt install python3 gcc libc6-dev binutils bubblewrap libx86emu-dev util-linux curl ca-certificates git
```

On Arch: `sudo pacman -S --needed python gcc binutils bubblewrap libx86emu curl git`.

Clone this repository and, from its root, run:

```bash
./rebench controls    # grade one correct and two flawed submissions
./rebench demo        # replay a recording at http://127.0.0.1:8770/
```

There is nothing to install or build. Stop the demo with Ctrl-C. It is a script making fixed tool calls, so you can see what the dashboard shows. It says nothing about what a model can do. It was recorded before the method became a separate option, so its method is shown as `legacy`.

## Run your model

**1. Install the agent.** re-bench drives [OpenCode](https://opencode.ai) and is tested with version 2.6.7:

```bash
curl -fsSL https://opencode.ai/v2/install | bash -s -- --version 2.6.7 --no-modify-path
export RE_BENCH_OPENCODE="$HOME/.opencode/bin/opencode"
```

The installer replaces any OpenCode already in `~/.opencode/bin`. If you keep a 2.6.7 binary somewhere else, set `RE_BENCH_OPENCODE` to its full path instead. Your own OpenCode settings are not used or changed.

**2. Check the machine.** This goes through the same agent, sandbox and tools a real attempt uses, using scripted replies instead of a model. If something is missing, it names the fault and exits with status 3:

```bash
./rebench doctor
```

It does not contact your model server, so it cannot tell you whether your model handles tool calls or images. Every run repeats this check before it starts.

For a full rehearsal, let OpenCode follow a fixed script through a whole attempt. The test passes only if all seven pictures are graded exact:

```bash
python3 -BEs -m unittest -v tests.test_snake.RunnerTests.test_real_runner
```

**3. Point it at your model server.** You need an OpenAI-compatible server over plain HTTP that supports streaming, tool calls and image input, such as `llama-server`:

```bash
export RE_BENCH_SERVER_URL=http://127.0.0.1:8080    # a trailing /v1 is fine
export RE_BENCH_MODEL_ALIAS=your-model    # the name your server uses
export RE_BENCH_CTX=262144                # the context your server really provides
```

This is long work, so give the model all the context it supports. We use 262,144 tokens where we can. The number must match the server's setting: too high and requests fail, too low and the agent forgets early.

**4. Run it and watch.** In two terminals:

```bash
./rebench run --run-id first-try
./rebench watch       # http://127.0.0.1:8770/
```

You can follow the agent's commands, emulator calls, files and pictures as it works. The run is graded when it ends, and the dashboard shows expected, submitted and difference images. Ctrl-C ends the attempt for good.

Everything is saved in `~/.local/state/re-bench/first-try/`. Start with `review_packet/REVIEW.md`.

To try the comparison view without a second run, copy the scripted demo next to yours:

```bash
cp -r assets/demo/scripted-snake ~/.local/state/re-bench/
./rebench compare scripted-snake first-try
```

The dashboard has the same view under **Compare**. This only shows you how it works. Expect warnings that the two runs used different settings, because one of them is a script. Delete the copy when you are done.

## Find out what helps

By default the agent gets the challenge and the facts about its environment, with no advice on how to work. Add a method and compare:

```bash
./rebench run --run-id none-s1    --seed 1                              # independent
./rebench run --run-id example-s1 --seed 1 --guidance example           # our example method
./rebench run --run-id mine-s1    --seed 1 --guidance my-method.md      # yours
./rebench compare none-s1 example-s1 mine-s1
```

The method is the only text that changes, and following it earns no points. [Running experiments](docs/experiments.md) covers fair pairs, your own methods, and what a few runs can and cannot tell you.

**Using a different agent?** Let it work wherever you like, then grade its files:

```bash
./rebench handout ../snake-attempt
./rebench grade --work ../snake-attempt --out ../snake-review
```

## Spoilers

The solution is in this repository, so that you can check our work. If you want to try the challenge yourself, stay out of `targets/snake/`, `tests/` and `assets/demo/`. [The Snake guide](docs/snake.md) is safe to read and explains the tools, rules and scoring.

Agents started with `./rebench run` cannot see the repository. For any other agent, share only what `./rebench handout` gives you.

## Know the limits

- **The solution is public.** A model trained after this release may have seen it. A solve by a newer model is weaker evidence.
- **It is one challenge.** It tests one kind of work on one small program. It is not a leaderboard.
- **Linux on x86-64 only.** We tested Debian 13 in a clean VM, and an Arch-based system. Other distributions may work, but we have not tested them with their normal security settings. `./rebench doctor` will tell you. On a Mac or Windows machine you would need an x86-64 Linux VM, which we have not tested.
- **The model server must be one you trust, over plain HTTP without an API key.** It receives the full conversation. For anything else, put a local proxy in front. Prompt sizes are checked in advance only with `llama-server`.
- **The sandbox is not a VM.** It uses Bubblewrap and Linux user namespaces, which let an ordinary user build one without root. Candidate commands cannot reach your files or the network, but they share your kernel. Some systems turn user namespaces off, and re-bench has no weaker mode to fall back to. Use a separate machine if sharing a kernel worries you.
- **Attempts cannot be paused or resumed.** If you stop one, its files are kept and graded, and it is marked as interrupted.
- **The toolchain is yours.** Attempts use your installed Python, GCC and binutils, so results from two machines are not strictly comparable.

## If something fails

| You see | Do this |
|---|---|
| `bwrap: setting up uid map: Permission denied` | Your system restricts user namespaces, which the sandbox needs. [Ubuntu 24.04 and later do this through AppArmor](https://gitlab.com/apparmor/apparmor/-/wikis/unprivileged_userns_restriction). You would need a profile that allows them for `/usr/bin/bwrap`. We have not tested one |
| `cannot find -lx86emu` | Install the libx86emu development package |
| `Run directory already exists` | Choose a new `--run-id`. Runs are never overwritten |
| `model server ... not ready` | Check the URL and that the server has finished loading |
| The run stops because the GPU is hot | It stops at 86 °C to protect your card. Change it with `--stop-temp`. If your model runs on another machine, use `--no-gpu-monitor` |
| `that port is in use` | Another dashboard is still running. Stop it with Ctrl-C, or add `--port 8771` |
| The dashboard is on a remote machine | It only listens locally. Use `ssh -L 8770:127.0.0.1:8770 yourhost`, with the same port number on both sides, and open `http://127.0.0.1:8770/` |
| A forwarded or built-in preview is blank or says `Forbidden Host` | The dashboard answers only to `127.0.0.1` and `localhost` on its own port. Open that address in a normal browser on the same machine |

To run the tests: `python3 -BEs -m unittest discover -s tests`. They need OpenCode, but no model or GPU.

## License

Code and documentation are under the [MIT license](LICENSE). The original artwork is dedicated to the public domain under CC0 1.0: the Snake pictures, wherever they appear here, and everything in [`assets/brand/`](assets/brand/README.md). `SNAKE.EXE` also contains Open Watcom runtime code and the CauseWay DOS extender, which keep their own terms: see [the notice](targets/snake/dist/NOTICE.TXT), [the Open Watcom license](targets/snake/dist/OWLICENS.TXT) and [the full CC0 text and details for the Snake files](targets/snake/LICENSE). If you share `SNAKE.EXE`, include the MIT license, the notice and the Open Watcom license. `./rebench handout` makes a directory that has all three.
