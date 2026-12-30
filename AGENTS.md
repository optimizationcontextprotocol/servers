# Agent rules

Rules for AI coding agents (and people) working in this repository. `CLAUDE.md` imports this file. The
[README](README.md) says what each server does and how to run it; [CONTRIBUTING.md](CONTRIBUTING.md) says how to
contribute.

## Rules

- **Scope:** one server per problem definition published with the specification, in its own folder under `src/`, with
  its own `pyproject.toml` and `uv.lock`. Open-source solvers and synthetic data only; no company names.
- **The specification decides.** A change to a problem definition goes to the
  [specification](https://github.com/optimizationcontextprotocol/optimizationcontextprotocol) first. Never edit the
  copies here by hand.
- **Never claim more than was proved.** The definition's reference evaluator computes every number a server reports.
  `optimal` and `infeasible` are reported only when the solver proves them for the definition's own objective.
- **Which branch:** start from `main`; there is no `draft` branch here. The servers follow the released protocol, so a
  change that needs an unreleased protocol version waits for that release.
- **Git:** a branch with one topic and a pull request, conventional commit messages, signed off (`git commit -s`).

## Checks before you say "done"

In the folder of each server you changed:

```sh
uv sync --locked
uv run ruff check && uv run ruff format --check
uv run pytest
```

Then run the conformance runner against it, as the [README](README.md) shows.
