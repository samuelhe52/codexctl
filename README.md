# codexctl

`codexctl` is a small command-line client for the local Codex app-server daemon. It starts, monitors, steers, queues, and stops Codex sessions. It also ships an agent skill so Claude Code and Codex can hand work to Codex models.

It talks to the daemon's own JSON-RPC protocol and has no dependencies beyond Python 3.11+. The protocol version comes from your installed Codex CLI, not from this repository, so new models, reasoning efforts, and speed tiers work without an update here.

## Requirements

- Codex CLI with the app-server daemon (tested with `codex-cli 0.158.0` on macOS)
- A running daemon: `codex app-server daemon start`
- Python 3.11 or later

## Install

```sh
git clone https://github.com/samuelhe52/codexctl.git
cd codexctl
./install.sh
```

The installer symlinks `codexctl` into `~/.local/bin`. Set `CODEXCTL_BIN_DIR` to change that location.

### Role presets

`start` and `review` take their model, effort, and service tier from a role preset in `~/.config/codexctl/roles.toml` (or `$XDG_CONFIG_HOME/codexctl/roles.toml`). Start from the example:

```sh
mkdir -p ~/.config/codexctl
cp roles.example.toml ~/.config/codexctl/roles.toml
```

Each `[roles.NAME]` table sets `model`, `effort`, and `tier`. `start` uses `default_role` unless you pass `--role`, `review` uses the `review` role, and `queue` applies a role only when you pass `--role` (otherwise the thread keeps its current settings). Explicit `--model`, `--effort`, and `--tier` flags override the role one setting at a time. When a role is needed and the file is missing or invalid, the command fails before contacting the daemon. Passing all three flags explicitly works without the file. `codexctl roles` prints the presets.

The file is the one place to update when models change; agents and skills should name roles, not models.

### Agent skill

The bundled [codexctl skill](skills/codexctl/SKILL.md) teaches agents how to start and supervise sessions, run reviews, and preserve the caller's constraints. `install.sh` doesn't install it; link it into each agent that should use it. Run these commands from the repository root after installing the CLI.

Claude Code:

```sh
mkdir -p ~/.claude/skills
ln -s "$PWD/skills/codexctl" ~/.claude/skills/codexctl
```

Codex:

```sh
mkdir -p "${CODEX_HOME:-$HOME/.codex}/skills"
ln -s "$PWD/skills/codexctl" "${CODEX_HOME:-$HOME/.codex}/skills/codexctl"
```

Restart the agent to discover the skill. Other skill-compatible agents can load the same `skills/codexctl` directory.

## Usage

Each command prints one JSON object. Errors print `{"error": "..."}` and exit with status 1.

```sh
codexctl models                                   # models, efforts, service tiers
codexctl roles                                    # role presets from roles.toml
codexctl start "Implement the parser fix" --name parser       # default role
codexctl start "Run the eval" --role runner --wait 3600       # block, then print a compact result
codexctl start "Critique this idea" --role debate --effort high   # explicit flags override the role
codexctl wait <threadId>                          # block until the active turn ends; compact result
codexctl watch <threadId> --seconds 120           # live events until the turn ends or time runs out
codexctl status <threadId>                        # thread state and latest persisted items
codexctl result <threadId>                        # full latest agent message
codexctl steer <threadId> "Focus on the loss code"
codexctl queue <threadId> "Now write the fix"     # waits for the running turn (--max-wait-previous), then starts a new one with the thread's pinned sandbox; doesn't wait for it
codexctl stop <threadId> --kill-processes
codexctl list
codexctl archive <threadId>
codexctl review --base main                       # built-in review (review role); waits and prints it
```

`review` runs Codex's built-in code reviewer in a new session. The target is uncommitted changes by default, or pass one of `--base BRANCH`, `--commit SHA`, or `--instructions TEXT`. It accepts the same role, model, effort, tier, cwd, name, sandbox, and `-c` options as `start`, and uses the `review` role by default. Its permissions default to full access (`danger-full-access`, approvals `never`). Pass `--sandbox read-only` for inspection. Unlike `start`, it waits for the review and prints the review text, up to `--wait` seconds (default 3600). The daemon interrupts a review as soon as its client disconnects, so run long reviews in the background instead of killing `codexctl`.

`wait` blocks until the thread's active turn ends, then prints a compact result: turn status, the final agent message, the command count, the number of failed commands with the last five of them (output clipped), and the changed files. If no turn is active, it returns that result for the last turn at once. `start --wait SECONDS` does the same right after starting. `start` without `--wait`, `queue`, and `steer` return once the work is handed off. Nothing notifies the caller when that turn ends, so their output includes `next`, the `codexctl wait` command for it. Unlike `review`, a turn keeps running if `codexctl` exits or times out, so it's safe to run `wait` again.

### Cheap supervision from Claude Code

Waiting doesn't need a model. Run `codexctl start ... --wait 7200` (or `codexctl wait <threadId>`) with Bash `run_in_background`, and Claude Code is notified when it exits. No tokens are spent while Codex works, and only the compact result comes back. Use `watch` and `steer` only when a run needs mid-course attention.

`start` options:

| Option | Meaning |
| --- | --- |
| `--role` | Role preset from `roles.toml` (default: `default_role`) |
| `--model` | Model id from `codexctl models`; overrides the role |
| `--effort` | Reasoning effort supported by the model; overrides the role |
| `--tier` | `priority` for Fast mode, `default` for standard speed; overrides the role |
| `--sandbox` | `read-only`, `workspace-write`, or `danger-full-access` (default) |
| `--ask-for-approval` | `never` (default) or `on-request` |
| `--approvals-reviewer` | `auto_review` (default) or `user`; only consulted with `on-request` |
| `--cwd` | Working directory for the session (default: current directory) |
| `--name` | Thread name shown in Codex history |
| `-c KEY=VALUE` | Codex config override; dotted keys work, and `VALUE` is parsed as JSON, falling back to a plain string |
| `--wait SECONDS` | Block until the turn ends, up to SECONDS, and print the compact result |
| `-` as prompt | Read the prompt from stdin (also works for the `steer` and `queue` message); blank text is rejected |

Sessions run on the shared daemon, so they keep running after `codexctl` exits. They also appear in `codex agents` and in Codex history.

## Behavior to know

- **Full access by default.** `start` and `review` use the `danger-full-access` sandbox with approvals set to `never`, so Codex can change files, git state, and remote hosts without asking. Pass `--sandbox read-only` for inspection. For Approve for me, pass `--sandbox workspace-write --ask-for-approval on-request` (reviewer `auto_review` is the default); eligible approval requests then go to the daemon's automatic reviewer.
- **Interrupting doesn't end commands.** `stop` interrupts the turn, but processes Codex already started keep running. `stop --kill-processes` ends them by archiving and then unarchiving the thread. The daemon ends a thread's processes when it is archived, and the thread stays usable afterwards.
- **In-progress items.** `status` reads persisted history, which may not include items from a turn that is still running. Use `watch` for live progress.
- **Permissions stay pinned.** `codexctl` records each thread's sandbox, approval policy, reviewer, and `-c` overrides in `~/.local/state/codexctl/threads.json`. It reapplies them when it reloads a thread and pins all three permission settings on every turn it starts. `queue` preserves recorded settings, including older full-access threads; for an untracked thread it records the full-access defaults. `queue --sandbox`, `--ask-for-approval`, and `--approvals-reviewer` update the corresponding settings for this and later turns. If a reload returns a different sandbox, no turn starts. Other clients don't apply this saved state. `status` reports pinned settings and `lastTurnPermissions` from the saved rollout.
- **Client requests go unanswered.** With approvals `never`, the daemon rarely asks clients anything; with `on-request`, it handles eligible approvals through Auto-review. Requests that still require a person, including approval requests when using reviewer `user`, are reported as `serverRequest` events; `codexctl` cannot answer them. Automatic review can deny an action, and permissions don't guarantee that a build or test will run.
- **Socket path.** The default is `~/.codex/app-server-control/app-server-control.sock`. Override it with `CODEXCTL_SOCK`.

## Protocol reference

To see the exact protocol your Codex version speaks:

```sh
codex app-server generate-json-schema --out /tmp/codex-schema
```

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests run against a fake daemon and don't need Codex installed.

## License

MIT
