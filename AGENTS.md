# AGENTS.md

This file provides guidance to agents when working with code in this repository.

## Purpose

This repo contains Jenkins CI and cron test scripts for the [E3SM](https://e3sm.org/) climate model. Scripts are run by Jenkins on HPC machines; they are not run locally.

## Workspace Layout (Jenkins)

Jenkins clones two repos side by side:
```
E3SM/
E3SM_test_scripts/
```
`setup_common.sh` auto-detects whether the E3SM repo is named `E3SM` or `ACME`. Override with `FORCE_REPO_PATH`.

## Script Structure

### Required boilerplate (every Jenkins script)
```bash
export SCRIPTROOT=$( cd "$( dirname "${BASH_SOURCE[0]}" )" && cd .. && pwd )
export CIME_MACHINE=$machine
source $SCRIPTROOT/util/setup_common.sh
```

### Naming convention
`jenkins/${machine}_${test_or_branch}.sh`

### What `setup_common.sh` does
1. Locates the E3SM repo and sets `$E3SMREPO`; exports `CIME_MODEL=e3sm`
2. Finds `jenkins_script` inside E3SM (`cime_config/scripts/jenkins_script`, falling back to older CIME locations) and sets `$RUNSCRIPT`
3. Sets `$THROTTLED_RUNSCRIPT` (`util/throttled_jenkins_job.py`) and `$MOVER_RUNSCRIPT` (`util/debug_mover_jenkins_job.py`), drop-in replacements for `$RUNSCRIPT` (see [Queue-Limited Runners](#queue-limited-runners-perlmutter-debug-qos))
4. If `$DEBUG` is set, all three become `echo <path>` (dry-run mode)
5. Makes the E3SM repo group/world readable and deletes stale `*.pyc` files in it
6. Sources `util/${CIME_MACHINE}_setup.sh` if it exists (loads modules, sets `$RUNSCRIPT_FLAGS`, etc.)

## Key Variables

| Variable | Description |
|---|---|
| `SCRIPTROOT` | Root of this repo |
| `CIME_MACHINE` | Machine name (e.g., `chrysalis`, `pm-cpu`, `frontier`) |
| `E3SMREPO` | Path to E3SM source repo |
| `RUNSCRIPT` | Path to `jenkins_script` inside E3SM |
| `THROTTLED_RUNSCRIPT` | Path to `util/throttled_jenkins_job.py` |
| `MOVER_RUNSCRIPT` | Path to `util/debug_mover_jenkins_job.py` |
| `RUNSCRIPT_FLAGS` | Extra flags, typically set in machine setup files |
| `SCREAM_MACHINE` | Set for SCREAM/EAMxx tests (often mirrors `CIME_MACHINE`) |
| `DEBUG` | If set, the runscript variables just echo their command (dry run) |
| `FORCE_REPO_PATH` | E3SM repo directory name next to this repo, if not `E3SM`/`ACME` |

## Common `$RUNSCRIPT` Flags

| Flag | Purpose |
|---|---|
| `-t <suite>` | Test suite (e.g., `e3sm_prod`, `e3sm_eamxx_v1_medres`) |
| `--compiler=<compiler>` | Compiler (e.g., `intel`, `oneapi-ifx`, `craycray-mphipcc`, `craygnu-mphipcc`) |
| `-O <branch>` or `-b <branch>` | Baseline branch for comparisons |
| `--baseline-compare` | Enable baseline comparison |
| `--pes-file <path>` | PE layout XML file |
| `-j <N>` | Number of parallel jobs |
| `--batch-build` | Build cases in batch jobs instead of on the login node |
| `--jenkins-id <X>` | Identifier for scripts running multiple test suites |
| `--scratch-root <path>` | Override scratch directory |

## Adding a New Jenkins Script

1. Create `jenkins/${machine}_${test}.sh`
2. Add the 3-line boilerplate (setting `CIME_MACHINE` to the target machine)
3. Call `$RUNSCRIPT` (or `$MOVER_RUNSCRIPT` / `$THROTTLED_RUNSCRIPT`) with the appropriate flags
4. If the machine needs environment setup (modules, scratch paths), add or update `util/${machine}_setup.sh`

Scripts that run several suites keep going after a failure and report it at the end:
```bash
exit_code=0
$RUNSCRIPT -t suite_a ... --jenkins-id A || exit_code=1
$RUNSCRIPT -t suite_b ... --jenkins-id B || exit_code=1
exit $exit_code
```

## Machine Setup Files (`util/`)

Each `util/${machine}_setup.sh` is machine-specific:
- Loads lmod/Python/modules needed by CIME
- Sets `$RUNSCRIPT_FLAGS` (e.g., `--scratch-root`)
- Sets `$PROJECT` if required by the batch system

## Queue-Limited Runners (Perlmutter debug QOS)

Two Python drop-in replacements for `jenkins_script` let test jobs use a queue with a small per-user job limit (e.g. Perlmutter's `debug` QOS: 5 submitted / 2 running jobs per user). Both accept the normal `jenkins_script` arguments plus their own options (which are not forwarded), finish by running `jenkins_script --use-existing-test-id` to wait for the tests and post to CDash, and share a `--timeout` budget (default `23:00:00`).

| Script | Variable | Own options | Progress log |
|---|---|---|---|
| `util/throttled_jenkins_job.py` | `$THROTTLED_RUNSCRIPT` | `--throttle-*` | `JENKINS_THROTTLE_<date>` |
| `util/debug_mover_jenkins_job.py` | `$MOVER_RUNSCRIPT` | `--mover-*` | `JENKINS_MOVER_<date>` |

- **Throttler:** runs `create_test --no-run`, then submits each built test to the limited queue when a slot is free and the test fits its node/walltime limits, otherwise to its normal queue. Self-resubmitting tests (e.g. PET) go last, a few at a time.
- **Mover:** creates cases with `create_test --no-build`, builds them in successive 1-node jobs in the limited queue (`--mover-build debug`, the default; `--mover-build jenkins` keeps the normal build), submits tests to their normal queue, and moves pending test jobs into the limited queue with `scontrol update` when they fit and a slot is free. Concurrent runs by the same user share slots via a state file next to `--mover-lockfile`.
- Currently used by `pm-cpu_next.sh` and `pm-cpu_next_intel.sh` (`$MOVER_RUNSCRIPT ... --batch-build`).
- `setup_common.sh` sets `$THROTTLED_RUNSCRIPT` and `$MOVER_RUNSCRIPT` on every machine, but only the pm-cpu jobs above use them. Their defaults assume Perlmutter's queues (`debug`, `regular_0`/`regular_1`) and both rely on Slurm commands, so another machine would need its own `--throttle-*`/`--mover-*` settings and Slurm.
- Each script's module docstring documents its behavior in detail; read it before changing either one.

## Alternative Test Runners

- `util/run_cime_tests.sh` - Runs CIME Python unit tests via cmake/ctest against CDash
- `util/run_e3sm_test.sh` + `util/run_e3sm_ctest/` - CMake+CTest project that tests `run_e3sm.template.csh` and posts results to CDash

## Other Tools

- `jenkins/bless_poll/jira_bless_poller.py` - Polls the SES Jira project for open bless-test-results tickets for this machine, runs `bless_test_results` per suite, then comments on and transitions the ticket. Unit tests: `python3 -m pytest jenkins/bless_poll/test_jira_bless_poller.py`
- `util/pace_archive.sh` - Uploads performance data to PACE; sourced by the `*_pace.sh` jobs
- `jenkins/*mam4xx*compare_performance*` - MAM4xx performance comparison runs and plots
- `cron/titan_cron.sh` - Legacy cron job for the retired Titan machine
