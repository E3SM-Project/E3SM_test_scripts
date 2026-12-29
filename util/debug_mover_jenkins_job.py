#!/usr/bin/env python3
"""
Drop-in replacement for E3SM's jenkins_script that builds the tests in a small
per-user queue (e.g. the Perlmutter "debug" QOS, 5 submitted / 2 running jobs
per user) and lets test jobs use that queue in addition to their normal queue
(e.g. "regular").

It accepts the same arguments as jenkins_script, plus a few --mover-* options.

How it works (default, --mover-build debug)
-------------------------------------------
1. Setup: create_test --no-build creates and sets up all cases on the login
   node (a few minutes, little memory).

2. Build: the cases are built by a succession of 1-node jobs in the small
   queue. Each runs

       timeout -s INT <walltime - margin> create_test --use-existing --no-run -j N <tests>

   for a share of the tests that are not built yet. Up to --mover-build-jobs
   such jobs run at a time; whenever one ends, the tests it did not finish
   go into the next one. An interrupted build resumes where it stopped
   (./case.build is incremental). A test whose build fails in a job that was
   not interrupted is a real failure and is not retried.

   Tests are submitted to their normal queue (create_test --use-existing on
   the login node) as soon as the build job that built them ends.

   The build falls back to create_test --use-existing on the remaining tests
   (with --batch-build if given, i.e. the old way) if a build job waits more
   than --mover-build-max-pending seconds to start, if build jobs keep
   failing, or for tests still not built after --mover-build-max-attempts
   build jobs.

3. Wait: jenkins_script --use-existing-test-id <test-id> waits for the tests,
   posts the results to CDash and cancels leftover jobs on timeout, as usual.

The --timeout budget (default 23:00:00) covers all of this. Old test data of
the suite is archived/deleted in the background, as in jenkins_generic_job.

With --mover-build jenkins, jenkins_script runs exactly as usual instead
(create_test creates, builds and submits everything itself), and only the
mover below is added.

The mover
---------
Alongside, a mover loop checks the queue every --mover-poll seconds. Pending
test jobs of this run (job name test.<case>.<test-id>) that sit in the normal
queue and would fit the small queue are moved there with

    scontrol update job=<id> qos=<queue> timelimit=<limit>

as long as the user has fewer than --mover-max-jobs jobs in it. A test fits if
it needs at most the queue's max nodes and the longest of its last
--mover-runtime-history recorded runtimes is at most --mover-runtime-fraction
of the queue's walltime. Everything else just stays where it is, so tests can
start in either queue, whichever is first.

Jobs waiting on a dependency or held are not moved. Self-resubmitting tests
(e.g. PET) need no special care: their follow-on jobs are submitted to the
normal queue again, and are moved like any other job if a slot is free.

Several concurrent runs of this script by the same user share the queue's
slots: candidates from all of them are kept in a state file next to
--mover-lockfile, and free slots always go to the job that was submitted
first, whichever run it belongs to. Builds come first: while any run still
builds in the small queue, no test jobs are moved into it, so build jobs get
the slots as soon as they free up.

Slurm refuses the update atomically when the queue is full (nothing about the
job changes), so a refused move is simply retried later.

Progress (BUILD/CANDIDATE/STAY/MOVED/STATUS lines) is printed to stdout and
written to JENKINS_MOVER_<date> in --mover-log-dir (default: the current
directory, next to jenkins_script's JENKINS_<date> log). Build job scripts,
their output and the create_test logs of the submit/fallback steps are in
<test-root>/debug_build.<machine>_<compiler>.<test-id>/.

Example
-------
  debug_mover_jenkins_job.py -t e3sm_developer --batch-build --compiler=gnu \\
      -O master --baseline-compare
"""

import argparse
import calendar
import collections
import fcntl
import glob
import json
import logging
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback

logger = logging.getLogger("mover")

# Options consumed by this script that must not be forwarded to jenkins_script.
# All of them take a value.
_OWN_OPTIONS = ("--mover-",)

# Pending reasons that mean "eligible, just waiting for a node". Jobs pending
# for any other reason (Dependency, JobHeldUser, BeginTime, ...) are left alone.
_ELIGIBLE_REASONS = ("Priority", "Resources", "None")

# scontrol output when the move violates a QOS limit (e.g. the queue is full)
_POLICY_RE = re.compile(r"violates accounting/QOS policy|QOSMax\w*Limit|AssocMax\w*Limit")

# Give up on a candidate after this many unexplained scontrol failures
_MAX_MOVE_ERRORS = 3

# Fall back to the old way of building after this many unexplained sbatch
# failures or build jobs that ended in an unexpected way
_MAX_BUILD_ERRORS = 3
_MAX_BROKEN_BUILD_JOBS = 2

# #SBATCH options of a case's .case.test that are not copied into build job
# scripts (the build job sets its own, or they describe the test's MPI layout)
_DROP_DIRECTIVES = frozenset(
    "-J --job-name -N --nodes -o --output -e --error -t --time -q --qos "
    "-p --partition -n --ntasks --ntasks-per-node --ntasks-per-core "
    "--ntasks-per-socket -c --cpus-per-task -A --account --mem --mem-per-cpu "
    "-d --dependency --array".split()
)

# Exit codes of `timeout` when it had to stop the command (INT, then KILL)
_TIMEOUT_EXIT_CODES = (124, 137)

_SIGNAL_RECEIVED = False


###############################################################################
def _locate_e3sm():
    ###############################################################################
    """Find the E3SM repo, put CIME on sys.path, and return (e3smrepo, jenkins_script)."""
    e3smrepo = os.environ.get("E3SMREPO")
    if not e3smrepo:
        here = os.path.dirname(os.path.abspath(__file__))
        e3smrepo = os.path.join(here, "..", "..", "E3SM")
    e3smrepo = os.path.abspath(e3smrepo)

    cimeroot = os.path.join(e3smrepo, "cime")
    if not os.path.isdir(os.path.join(cimeroot, "CIME")):
        sys.exit(f"ERROR: Could not find CIME under {e3smrepo} (set E3SMREPO)")

    jenkins_script = os.path.join(e3smrepo, "cime_config", "scripts", "jenkins_script")
    if not os.path.isfile(jenkins_script):
        sys.exit(f"ERROR: Could not find {jenkins_script}")

    sys.path.insert(0, cimeroot)
    os.environ["CIMEROOT"] = cimeroot
    os.environ.setdefault("CIME_MODEL", "e3sm")

    return e3smrepo, jenkins_script


###############################################################################
def _strip_own_options(argv):
    ###############################################################################
    """
    Remove this script's own options from argv so the rest can be forwarded to
    jenkins_script.

    >>> _strip_own_options(["-t", "s", "--mover-poll", "1", "--mover-queue=debug", "-O", "m"])
    ['-t', 's', '-O', 'm']
    """
    result = []
    skip_next = False
    for arg in argv:
        if skip_next:
            skip_next = False
        elif arg.startswith(_OWN_OPTIONS):
            skip_next = "=" not in arg
        else:
            result.append(arg)
    return result


###############################################################################
def parse_command_line(argv, default_baseline):
    ###############################################################################
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )

    mov = parser.add_argument_group("mover options (not forwarded to jenkins_script)")
    mov.add_argument(
        "--mover-queue",
        default="debug",
        help="QOS to move pending test jobs into. Default: %(default)s",
    )
    mov.add_argument(
        "--mover-from-qos",
        default="regular_0,regular_1",
        help="Comma-separated QOS names (as shown by squeue) whose pending jobs "
        "may be moved. Default: %(default)s",
    )
    mov.add_argument(
        "--mover-max-jobs",
        type=int,
        default=5,
        help="Max jobs this user may have (pending+running) in --mover-queue, "
        "counting jobs from other workflows. Default: %(default)s",
    )
    mov.add_argument(
        "--mover-max-nodes",
        type=int,
        help="Max nodes for a job to be moved. Default: the queue's nodemax "
        "from config_batch.xml",
    )
    mov.add_argument(
        "--mover-walltime",
        help="Max walltime in --mover-queue. Moved jobs get at most this time "
        "limit. Default: the queue's walltimemax from config_batch.xml",
    )
    mov.add_argument(
        "--mover-runtime-fraction",
        type=float,
        default=0.8,
        help="A test is moved only if its recent recorded runtimes are at most "
        "this fraction of --mover-walltime. Default: %(default)s",
    )
    mov.add_argument(
        "--mover-runtime-history",
        type=int,
        default=10,
        help="Number of most recent recorded runtimes to consider; the longest "
        "of them is used. Default: %(default)s",
    )
    mov.add_argument(
        "--mover-unknown-runtime",
        choices=["move", "stay"],
        default="move",
        help="What to do with tests with no recorded runtime. Default: %(default)s",
    )
    mov.add_argument(
        "--mover-poll",
        type=int,
        default=30,
        help="Seconds between queue checks. Default: %(default)s",
    )
    mov.add_argument(
        "--mover-lockfile",
        default=os.path.join(os.path.expanduser("~"), ".e3sm_jenkins_mover.lock"),
        help="Lock file shared by concurrent runs of the same user. Their shared "
        "state is kept in <lockfile>.json. Default: %(default)s",
    )
    mov.add_argument(
        "--mover-log-dir",
        default=os.getcwd(),
        help="Directory for the JENKINS_MOVER_<date> log (also printed to "
        "stdout). Default: current directory, next to jenkins_script's "
        "JENKINS_<date> log",
    )

    bld = parser.add_argument_group("build options (not forwarded to jenkins_script)")
    bld.add_argument(
        "--mover-build",
        choices=["debug", "jenkins"],
        default="debug",
        help="debug: build in successive jobs in --mover-queue, then submit; "
        "jenkins: let jenkins_script build and submit as usual. Default: %(default)s",
    )
    bld.add_argument(
        "--mover-build-jobs",
        type=int,
        default=2,
        help="Max build jobs of this run in --mover-queue at a time. Default: %(default)s",
    )
    bld.add_argument(
        "--mover-build-parallel",
        type=int,
        default=32,
        help="create_test -j inside a build job. Default: %(default)s",
    )
    bld.add_argument(
        "--mover-build-margin",
        type=int,
        default=180,
        help="Seconds before the build job's time limit at which create_test is "
        "interrupted. Default: %(default)s",
    )
    bld.add_argument(
        "--mover-build-max-attempts",
        type=int,
        default=3,
        help="Build jobs a test may be part of before it falls back to the old "
        "way of building. Default: %(default)s",
    )
    bld.add_argument(
        "--mover-build-max-pending",
        type=int,
        default=3600,
        help="If a build job waits longer than this many seconds to start, it is "
        "cancelled and the remaining tests are built the old way. Default: %(default)s",
    )
    bld.add_argument(
        "--mover-build-setup",
        default=None,
        help="Shell file sourced by build jobs to set up the environment. "
        "Default: util/<machine>_setup.sh of this repo, if it exists",
    )
    bld.add_argument(
        "--mover-build-sbatch-args",
        default="",
        help="Extra sbatch arguments for build jobs, as one string (use "
        "--mover-build-sbatch-args='--opt ...'). The #SBATCH "
        "lines of a case's .case.test (e.g. --constraint) and --account=<PROJECT> "
        "are used anyway.",
    )

    # Arguments needed to know the test-id and to reproduce jenkins_generic_job's
    # create_test call. Everything is forwarded to jenkins_script (except
    # --timeout in debug build mode, which covers all phases).
    jgj = parser.add_argument_group("jenkins_script options used for create_test")
    jgj.add_argument("-g", "--generate-baselines", action="store_true")
    jgj.add_argument("--baseline-compare", action="store_true")
    jgj.add_argument("--batch-build", action="store_true")
    jgj.add_argument("-b", "--baseline-name", default=default_baseline)
    jgj.add_argument("-B", "--baseline-root")
    jgj.add_argument("-O", "--override-baseline-name")
    jgj.add_argument("-t", "--test-suite")
    jgj.add_argument("-r", "--scratch-root")
    jgj.add_argument("-j", "--parallel-jobs", type=int)
    jgj.add_argument("--walltime")
    jgj.add_argument("-m", "--machine")
    jgj.add_argument("--compiler")
    jgj.add_argument("-q", "--queue")
    jgj.add_argument("--save-timing", action="store_true")
    jgj.add_argument("--pes-file")
    jgj.add_argument("--jenkins-id")
    jgj.add_argument("--driver")
    jgj.add_argument("--timeout", default="23:00:00")
    jgj.add_argument("--no-batch", action="store_true", help=argparse.SUPPRESS)
    jgj.add_argument("--use-existing-test-id", help=argparse.SUPPRESS)

    args, _ = parser.parse_known_args(argv)

    if args.no_batch:
        parser.error("--no-batch makes no sense with the mover")
    if args.use_existing_test_id:
        parser.error("--use-existing-test-id: call jenkins_script directly instead")
    if args.baseline_name is None and (args.jenkins_id is None or args.mover_build == "debug"):
        parser.error(
            "Failed to probe baseline name from git branch, please provide -b. "
            "It is needed to form the test-id."
        )
    if args.mover_max_jobs < 1:
        parser.error("--mover-max-jobs must be >= 1")
    if args.mover_runtime_history < 1:
        parser.error("--mover-runtime-history must be >= 1")
    if args.mover_build_jobs < 1:
        parser.error("--mover-build-jobs must be >= 1")
    if args.mover_build_max_attempts < 1:
        parser.error("--mover-build-max-attempts must be >= 1")

    forwarded = _strip_own_options(argv)
    if args.mover_build == "debug":
        forwarded = _strip_option(forwarded, "--timeout")
    return args, forwarded


###############################################################################
def _strip_option(argv, option):
    ###############################################################################
    """
    Remove an option that takes a value from argv.

    >>> _strip_option(["-t", "s", "--timeout", "1:00:00", "-O", "m", "--timeout=5"], "--timeout")
    ['-t', 's', '-O', 'm']
    """
    result = []
    skip_next = False
    for arg in argv:
        if skip_next:
            skip_next = False
        elif arg == option:
            skip_next = True
        elif not arg.startswith(option + "="):
            result.append(arg)
    return result


###############################################################################
def _to_seconds(limit):
    ###############################################################################
    """
    Convert a Slurm time ([D-]HH:MM:SS, MM:SS or minutes) to seconds, or None.

    >>> _to_seconds("32:00"), _to_seconds("1:00:00"), _to_seconds("1-02:00:00")
    (1920, 3600, 93600)
    >>> _to_seconds("30"), _to_seconds("UNLIMITED")
    (1800, None)
    """
    m = re.fullmatch(r"(?:(\d+)-)?(\d+)(?::(\d+))?(?::(\d+))?", limit.strip())
    if not m:
        return None
    days, a, b, c = m.groups()
    if b is None:  # plain minutes (or D-HH)
        secs = int(a) * (3600 if days else 60)
    elif c is None:  # MM:SS, or D-HH:MM
        secs = int(a) * 3600 + int(b) * 60 if days else int(a) * 60 + int(b)
    else:
        secs = int(a) * 3600 + int(b) * 60 + int(c)
    return secs + int(days or 0) * 86400


###############################################################################
def _hhmmss(secs):
    ###############################################################################
    """
    >>> _hhmmss(1800), _hhmmss(1920)
    ('00:30:00', '00:32:00')
    """
    return f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}"


###############################################################################
def _recent_max_runtime(baseline_root, test_name, history):
    ###############################################################################
    """
    Longest of the last `history` runtimes recorded in the baseline walltimes
    file (the file CIME's provenance module appends to), or None.
    """
    if not baseline_root:
        return None
    path = os.path.join(baseline_root, "walltimes", test_name, "walltimes")
    try:
        with open(path) as fd:
            times = [int(line.split()[0]) for line in fd if line.strip()]
    except (OSError, ValueError, IndexError):
        return None
    return max(times[-history:]) if times else None


###############################################################################
class _Job(object):
    ###############################################################################
    def __init__(self, fields):
        self.id, self.qos, self.state, self.reason, submit, nodes, limit, self.workdir, self.name = fields
        try:
            self.submit = calendar.timegm(time.strptime(submit, "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            self.submit = 0
        try:
            self.nodes = int(nodes)
        except ValueError:
            self.nodes = None
        self.limit = _to_seconds(limit)

    @property
    def case(self):
        return self.name[len("test."):] if self.name.startswith("test.") else self.name


###############################################################################
class Mover(object):
    ###############################################################################
    def __init__(self, args, test_id_root, start_time, test_id=None):
        self._queue = args.mover_queue
        self._from_qos = set(q.strip() for q in args.mover_from_qos.split(",") if q.strip())
        self._max_jobs = args.mover_max_jobs
        self._max_nodes = args.mover_max_nodes
        self._walltime = None if args.mover_walltime is None else _to_seconds(args.mover_walltime)
        self._fraction = args.mover_runtime_fraction
        self._history = args.mover_runtime_history
        self._unknown_moves = args.mover_unknown_runtime == "move"
        self._lockfile = args.mover_lockfile
        self._statefile = args.mover_lockfile + ".json"
        self._stale_after = max(20 * args.mover_poll, 900)
        self._user = os.environ.get("USER") or os.getlogin()
        self._me = f"{socket.gethostname()}:{os.getpid()}"

        # Own jobs are test.<case>.<test_id_root><timestamp>, with a timestamp
        # no older than this script (jenkins_generic_job picks it at startup)
        self._own_re = re.compile(
            r"\.(" + re.escape(test_id_root) + r"(\d{6}(?:\d{2})?)_(\d{6}))$"
        )
        self._not_before = time.strftime("%Y%m%d_%H%M%S", time.localtime(start_time - 300))
        self.test_id = test_id  # found from the first own job if not known

        # Set while this run builds in the queue: no run moves test jobs then
        self.building = False
        self._paused_for = None
        # The user's jobs as of the last step (None if squeue failed), and
        # the time just before squeue was called
        self.last_jobs = None
        self.last_jobs_time = 0

        self._limits_resolved = False
        self._queue_usable = True
        self._verdicts = {}  # job id -> (movable, limit secs or reason)
        self._moved = {}  # job id -> case, own jobs moved to the queue by any run
        self._last_status = None
        self._step_errors = {}

    # ------------------------------------------------------------- helpers
    def _squeue(self):
        """All of this user's jobs as _Job objects, or None on error."""
        cmd = ["squeue", "-h", "-u", self._user, "-o", "%i|%q|%t|%r|%V|%D|%l|%Z|%j"]
        try:
            out = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            logger.warning(f"WARNING: squeue failed: {e}")
            return None
        if out.returncode != 0:
            logger.warning(f"WARNING: squeue failed: {out.stderr.strip()}")
            return None

        jobs = []
        for line in out.stdout.splitlines():
            fields = line.split("|", 8)
            if len(fields) == 9:
                jobs.append(_Job(fields))
        return jobs

    def _is_own(self, job):
        if not job.name.startswith("test."):
            return False
        m = self._own_re.search(job.name)
        if not m:
            return False
        if self.test_id is None:
            date = m.group(2) if len(m.group(2)) == 8 else "20" + m.group(2)
            if f"{date}_{m.group(3)}" < self._not_before:
                return False  # an earlier run of the same suite
            self.test_id = m.group(1)
            logger.info(f"Found jobs of test-id {self.test_id}")
        return m.group(1) == self.test_id

    def _waiting_in_normal_queue(self, job):
        return job.state == "PD" and job.qos in self._from_qos and job.reason in _ELIGIBLE_REASONS

    def resolve_limits(self, case_dir):
        """Read the queue's limits from a case. Returns (walltime secs or None, max nodes)."""
        from CIME.case import Case

        with Case(case_dir, read_only=True) as case:
            self._resolve_limits(case)
        return (self._walltime if self._queue_usable else None), self._max_nodes

    def _resolve_limits(self, case):
        """Fill in node/walltime limits for the queue from config_batch.xml."""
        if self._limits_resolved:
            return
        self._limits_resolved = True

        qnodes = case.get_env("batch").get_all_queues(name=self._queue)
        if qnodes:
            specs = case.get_env("batch").get_queue_specs(qnodes[0])
            nodemax, walltimemax = specs[1], specs[5]
            if self._max_nodes is None:
                self._max_nodes = nodemax
            if self._walltime is None and walltimemax:
                self._walltime = _to_seconds(walltimemax)
        if self._walltime is None:
            self._queue_usable = False
            logger.warning(
                f"WARNING: no walltime known for queue '{self._queue}' (not in "
                "config_batch.xml?), use --mover-walltime. No jobs will be moved."
            )
            return
        logger.info(
            f"Mover queue '{self._queue}': max {self._max_jobs} jobs, max nodes "
            f"{self._max_nodes}, walltime {_hhmmss(self._walltime)}, runtime cutoff "
            f"{int(self._fraction * self._walltime)}s (longest of last {self._history} runs)"
        )

    def _classify(self, job):
        """Decide once per job whether it may be moved. Returns (movable, limit or reason)."""
        from CIME.case import Case
        from CIME.test_status import TestStatus

        test_name = TestStatus(test_dir=job.workdir).get_name()
        with Case(job.workdir, read_only=True) as case:
            self._resolve_limits(case)
            baseline_root = case.get_value("BASELINE_ROOT")
        est = _recent_max_runtime(baseline_root, test_name, self._history)

        reason = None
        if not self._queue_usable:
            reason = f"queue '{self._queue}' not usable"
        elif self._max_nodes is not None and job.nodes is not None and job.nodes > self._max_nodes:
            reason = f"needs {job.nodes} nodes > {self._max_nodes}"
        elif est is None and not self._unknown_moves:
            reason = "no recorded runtime"
        elif est is not None and est > self._fraction * self._walltime:
            reason = f"recent runtime {est}s too close to {_hhmmss(self._walltime)}"

        est_txt = "unknown" if est is None else f"{est}s"
        if reason:
            logger.info(f"STAY {job.case}: job {job.id} stays in {job.qos} ({reason})")
            return False, reason

        limit = self._walltime if job.limit is None else min(job.limit, self._walltime)
        logger.info(
            f"CANDIDATE {job.case}: job {job.id} can move to {self._queue} "
            f"(nodes={job.nodes}, recent runtime={est_txt}, limit {_hhmmss(limit)})"
        )
        return True, limit

    def _move(self, jobid, limit):
        """Return 'ok', 'full' or an error message."""
        cmd = ["scontrol", "update", f"job={jobid}", f"qos={self._queue}", f"timelimit={_hhmmss(limit)}"]
        try:
            out = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return str(e)
        if out.returncode == 0:
            return "ok"
        if _POLICY_RE.search(out.stdout):
            return "full"
        return out.stdout.strip() or f"exit code {out.returncode}"

    # ------------------------------------------------------------- state file
    def _read_state(self):
        try:
            with open(self._statefile) as fd:
                state = json.load(fd)
        except (OSError, ValueError):
            state = {}
        state.setdefault("movers", {})
        state.setdefault("jobs", {})
        return state

    def _write_state(self, state):
        tmp = f"{self._statefile}.{self._me}.tmp"
        with open(tmp, "w") as fd:
            json.dump(state, fd, indent=1, sort_keys=True)
        os.replace(tmp, self._statefile)

    def _locked(self):
        fd = open(self._lockfile, "a")
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    # ------------------------------------------------------------- main step
    def step(self):
        try:
            self._step()
        except Exception as e:  # keep going; a transient hiccup must not kill the run
            msg = f"{type(e).__name__}: {e}"
            if self._step_errors.get("step") != msg:
                self._step_errors["step"] = msg
                logger.warning(f"WARNING: mover step failed: {msg}\n{traceback.format_exc()}")
            else:
                logger.warning(f"WARNING: mover step failed again: {msg}")
        else:
            self._step_errors.pop("step", None)

    def _step(self):
        lock = self._locked()
        try:
            self.last_jobs = None
            listing_time = time.time()
            jobs = self._squeue()
            if jobs is None:
                return
            self.last_jobs, self.last_jobs_time = jobs, listing_time
            by_id = {j.id: j for j in jobs}
            now = time.time()

            # Classify own jobs waiting in the normal queue
            own = [j for j in jobs if self._is_own(j)]
            for job in own:
                if job.qos == self._queue:
                    self._moved.setdefault(job.id, job.case)
            mine = {}
            for job in own:
                if not self._waiting_in_normal_queue(job):
                    continue
                if job.id not in self._verdicts:
                    try:
                        self._verdicts[job.id] = self._classify(job)
                    except Exception as e:
                        self._verdicts[job.id] = (False, f"could not classify: {e}")
                        logger.warning(f"WARNING: cannot classify {job.case} (job {job.id}): {e}")
                movable, limit = self._verdicts[job.id]
                if movable:
                    mine[job.id] = {"owner": self._me, "submit": job.submit, "limit": limit, "case": job.case}

            # Shared state: drop stale runs and our old entries, add current ones
            state = self._read_state()
            state["movers"][self._me] = {"heartbeat": now, "test_id": self.test_id}
            for who, info in list(state["movers"].items()):
                if now - info.get("heartbeat", 0) > self._stale_after:
                    logger.info(f"Forgetting stale mover {who} (test-id {info.get('test_id')})")
                    del state["movers"][who]
            state["jobs"] = {
                jid: e for jid, e in state["jobs"].items()
                if e.get("owner") != self._me and e.get("owner") in state["movers"]
                and jid in by_id and self._waiting_in_normal_queue(by_id[jid])
            }
            state["jobs"].update(mine)

            # Runs building in the queue (builds go first: nobody moves then)
            builders = state.setdefault("builders", {})
            if self.building:
                builders[self._me] = {"heartbeat": now, "test_id": self.test_id}
            else:
                builders.pop(self._me, None)
            for who in list(builders):
                if who not in state["movers"]:
                    del builders[who]
            paused_for = ", ".join(sorted(str(b.get("test_id")) for b in builders.values())) or None
            if paused_for != self._paused_for:
                if paused_for:
                    logger.info(f"PAUSED: not moving test jobs while builds run in {self._queue} for {paused_for}")
                else:
                    logger.info(f"RESUMED: no builds in {self._queue} any more, moving test jobs")
                self._paused_for = paused_for

            # Fill free slots, oldest submission first across all runs
            in_queue = sum(1 for j in jobs if j.qos == self._queue)
            free = 0 if paused_for else self._max_jobs - in_queue
            candidates = sorted(state["jobs"].items(), key=lambda kv: (kv[1]["submit"], kv[0]))
            for jid, entry in candidates:
                if free <= 0:
                    break
                result = self._move(jid, entry["limit"])
                if result == "ok":
                    free -= 1
                    del state["jobs"][jid]
                    whose = "" if entry["owner"] == self._me else f" (for {entry['owner']})"
                    if jid in by_id:
                        by_id[jid].qos = self._queue  # for the status line
                    logger.info(
                        f"MOVED {entry['case']}: job {jid} to {self._queue}, "
                        f"limit {_hhmmss(entry['limit'])}{whose}"
                    )
                    if entry["owner"] == self._me:
                        self._moved[jid] = entry["case"]
                    in_queue += 1
                elif result == "full":
                    logger.info(f"Queue '{self._queue}' refused job {jid} (full?), retrying later")
                    break
                else:
                    entry["errors"] = entry.get("errors", 0) + 1
                    logger.warning(f"WARNING: moving job {jid} ({entry['case']}) failed: {result}")
                    if entry["errors"] >= _MAX_MOVE_ERRORS:
                        logger.warning(f"WARNING: giving up on moving job {jid}")
                        del state["jobs"][jid]
                        if jid in self._verdicts:
                            self._verdicts[jid] = (False, "move failed")

            self._write_state(state)
        finally:
            lock.close()

        self._log_status(own, in_queue, state)

    def _log_status(self, own, user_in_queue, state):
        waiting = [j for j in own if self._waiting_in_normal_queue(j)]
        movable = sum(1 for j in waiting if self._verdicts.get(j.id, (False,))[0])
        in_q = [j for j in own if j.qos == self._queue]
        other = [j for j in own if j.qos != self._queue]
        status = (
            f"test-id={self.test_id} jobs: {self._queue} {sum(j.state == 'R' for j in in_q)} running/"
            f"{sum(j.state == 'PD' for j in in_q)} pending; other queues "
            f"{sum(j.state == 'R' for j in other)} running/{sum(j.state == 'PD' for j in other)} pending "
            f"(movable {movable}, staying {len(waiting) - movable}); moved so far {len(self._moved)}; "
            f"user's {self._queue} jobs {user_in_queue}/{self._max_jobs}; "
            f"active movers {len(state['movers'])}, candidates from all {len(state['jobs'])}"
        )
        if status != self._last_status:
            self._last_status = status
            logger.info(f"STATUS: {status}")

    def unregister(self):
        try:
            lock = self._locked()
            try:
                state = self._read_state()
                state["movers"].pop(self._me, None)
                state.setdefault("builders", {}).pop(self._me, None)
                state["jobs"] = {k: v for k, v in state["jobs"].items() if v.get("owner") != self._me}
                self._write_state(state)
            finally:
                lock.close()
        except Exception as e:
            logger.warning(f"WARNING: could not unregister from {self._statefile}: {e}")


###############################################################################
def _case_directives(case_dir):
    ###############################################################################
    """
    The #SBATCH lines of a case's .case.test that also apply to a build job
    (e.g. --constraint=cpu), without job-specific ones (nodes, time, name, ...).
    """
    keep = []
    try:
        with open(os.path.join(case_dir, ".case.test")) as fd:
            for line in fd:
                m = re.match(r"#SBATCH\s+(-{1,2}[A-Za-z][\w-]*)", line)
                if m and m.group(1) not in _DROP_DIRECTIVES:
                    keep.append(line.strip())
    except OSError:
        return None
    return keep


###############################################################################
def _split(tests, ngroups):
    ###############################################################################
    """
    Deal tests (or anything else) round-robin into ngroups non-empty groups.

    >>> _split(["a", "b", "c", "d", "e"], 2)
    [['a', 'c', 'e'], ['b', 'd']]
    >>> _split(["a"], 3)
    [['a']]
    """
    ngroups = max(1, min(ngroups, len(tests)))
    return [tests[i::ngroups] for i in range(ngroups)]


###############################################################################
class _BuildJob(object):
    ###############################################################################
    def __init__(self, number, tests, rcfile, outfile):
        self.number = number
        self.tests = tests
        self.rcfile = rcfile
        self.outfile = outfile
        self.submitted = time.time()
        self.started = None
        self.cancelled = False


###############################################################################
class DebugBuilder(object):
    ###############################################################################
    """
    Builds the (already set up) tests of a test-id in successive 1-node jobs in
    the mover's queue, submits each test to its normal queue once built, and
    falls back to building the old way when that does not work out.
    """

    def __init__(self, args, mover, test_root, test_id, mach_name, compiler, create_test, baseline_args=()):
        self._mover = mover
        self._queue = args.mover_queue
        self._njobs = args.mover_build_jobs
        self._parallel = args.mover_build_parallel
        self._margin = args.mover_build_margin
        self._max_attempts = args.mover_build_max_attempts
        self._max_pending = args.mover_build_max_pending
        self._setup = args.mover_build_setup
        self._extra = shlex.split(args.mover_build_sbatch_args or "")
        self._batch_build = args.batch_build
        self._fallback_parallel = args.parallel_jobs

        self._test_root = test_root
        self._test_id = test_id
        self._mach_name = mach_name
        self._compiler = compiler
        self._create_test = create_test
        # create_test --use-existing needs the same -c/-g -b as the setup: the
        # case directories are <test>.C.<test-id> (G for generate) then
        self._baseline_args = list(baseline_args)
        self._dirs = {}  # test name -> case directory
        # test name -> its EXEROOT. Tests that share an executable (E3SM
        # share_exes) share an EXEROOT, and only one create_test may build it at
        # a time, so such a build group always goes to one build job together.
        self._group = {}
        self._work_dir = os.path.join(test_root, f"debug_build.{mach_name}_{compiler}.{test_id}")

        self.tests = []
        self._walltime = None
        self._directives = []
        self._project = None

        self._jobs = {}  # job id -> _BuildJob, submitted and not yet seen finished
        self._assigned = collections.Counter()  # test -> build jobs it was part of
        self._given_up = set()  # real build failures
        self._handed_off = set()  # submitted to run, or to the fallback
        self._to_submit = []  # built, to be submitted to run
        self._nsubmitted = 0
        self._nsubmit_steps = 0
        self._submit_errors = 0
        self._broken_jobs = 0
        self._refused_since = None
        self._fallback_reason = None
        self._fallback_proc = None
        self._fallback_tests = set()
        self._fallback_log = None
        self.done = False

    # ------------------------------------------------------------- helpers
    def _test_dir(self, test):
        return self._dirs[test]

    def _state(self, test):
        """'built', 'failed', 'unbuilt', or 'setup_failed'."""
        from CIME.test_status import (
            TestStatus,
            CREATE_NEWCASE_PHASE,
            XML_PHASE,
            SETUP_PHASE,
            SHAREDLIB_BUILD_PHASE,
            MODEL_BUILD_PHASE,
            TEST_PASS_STATUS,
            TEST_FAIL_STATUS,
        )

        try:
            ts = TestStatus(test_dir=self._test_dir(test), test_name=test)
        except Exception as e:
            # Let create_test sort it out rather than silently dropping the test
            logger.warning(f"WARNING: cannot read TestStatus of {test}: {e}")
            return "unbuilt"
        for phase in (CREATE_NEWCASE_PHASE, XML_PHASE, SETUP_PHASE):
            if ts.get_status(phase) == TEST_FAIL_STATUS:
                return "setup_failed"
        if ts.get_status(MODEL_BUILD_PHASE) == TEST_PASS_STATUS:
            return "built"
        if TEST_FAIL_STATUS in (ts.get_status(SHAREDLIB_BUILD_PHASE), ts.get_status(MODEL_BUILD_PHASE)):
            return "failed"
        return "unbuilt"

    def _create_test_cmd(self, tests, *extra):
        return [
            self._create_test, "--use-existing", "-t", self._test_id,
            "--test-root", self._test_root,
            "--machine", self._mach_name, "--compiler", self._compiler,
        ] + self._baseline_args + list(extra) + sorted(tests)

    def _active_tests(self):
        return set(t for job in self._jobs.values() for t in job.tests)

    def _group_of(self, test):
        return self._group.get(test, test)

    def _busy_groups(self, pool):
        """Build groups with a test still being built or still to be built (pool from _pool())."""
        busy = self._active_tests() | set(pool)
        if self._fallback_proc is not None and self._fallback_proc.poll() is None:
            busy |= self._fallback_tests
        return set(self._group_of(t) for t in busy)

    def _pool(self):
        """Tests still to be built, not in an active build job."""
        busy = self._active_tests() | self._handed_off | self._given_up | set(self._to_submit)
        return [t for t in self.tests if t not in busy and self._state(t) in ("unbuilt", "failed")]

    def _fall_back(self, reason):
        if self._fallback_reason is None:
            self._fallback_reason = reason
            logger.warning(f"BUILD: falling back to building the old way: {reason}")

    # ------------------------------------------------------------- setup
    def prepare(self):
        """Find the set-up tests and the build job settings."""
        from CIME.case import Case
        from CIME.test_status import TestStatus

        os.makedirs(self._work_dir, exist_ok=True)
        try:
            os.chmod(self._work_dir, 0o2775)
        except OSError:
            pass

        suffix = "." + self._test_id
        for path in sorted(glob.glob(os.path.join(self._test_root, f"*.{self._mach_name}_{self._compiler}*{suffix}"))):
            if not os.path.isfile(os.path.join(path, "TestStatus")):
                continue
            try:
                test = TestStatus(test_dir=path).get_name()
            except Exception as e:
                logger.warning(f"WARNING: cannot read {path}/TestStatus: {e}")
                continue
            self._dirs[test] = path
            self.tests.append(test)
            try:
                with Case(path, read_only=True) as case:
                    self._group[test] = os.path.normpath(case.get_value("EXEROOT"))
            except Exception as e:
                # Its EXEROOT may still be shared on disk with tests in another
                # build job, so do not guess
                self._fall_back(f"cannot get EXEROOT of {test} to find its build group: {e}")

        leader_suite = self._named_leader_suite()
        if leader_suite is not None:
            self._fall_back(
                f"share suite '{leader_suite}' names a build leader, so create_test would refuse "
                "the partial build groups of retries"
            )

        states = collections.Counter(self._state(t) for t in self.tests)
        sizes = collections.Counter(self._group_of(t) for t in self.tests)
        logger.info(
            f"BUILD: {len(self.tests)} tests: " + ", ".join(f"{n} {s}" for s, n in sorted(states.items()))
            + f"; {len(sizes)} build groups (largest {max(sizes.values(), default=0)} tests)"
        )
        for test in self.tests:
            if self._state(test) == "setup_failed":
                continue
            self._walltime, _ = self._mover.resolve_limits(self._test_dir(test))
            self._directives = _case_directives(self._test_dir(test)) or []
            with Case(self._test_dir(test), read_only=True) as case:
                try:
                    self._project = case.get_value("PROJECT", subgroup="case.test")
                except Exception as e:
                    logger.warning(f"WARNING: cannot get PROJECT of {test}, using sbatch's default account: {e}")
            break

        if self._setup is None:
            here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            setup = os.path.join(os.environ.get("SCRIPTROOT", here), "util", f"{self._mach_name}_setup.sh")
            self._setup = setup if os.path.isfile(setup) else ""

        if self._walltime is None:
            self._fall_back(f"no walltime known for queue '{self._queue}'")
        elif self._walltime - self._margin < 300:
            self._fall_back(f"walltime {_hhmmss(self._walltime)} of '{self._queue}' too short to build")
        else:
            logger.info(
                f"BUILD: building in up to {self._njobs} 1-node '{self._queue}' jobs at a time, "
                f"create_test -j {self._parallel}, interrupted after "
                f"{_hhmmss(self._walltime - self._margin)}; files in {self._work_dir}"
            )

    def _named_leader_suite(self):
        """
        A share suite with these tests that names its build leader ("share":
        "<test>"), or None. CIME's get_build_groups() fails the whole
        create_test if such a leader is not among the tests given, which
        happens when a retry or the fallback gets only part of a build group.
        """
        try:
            from CIME.get_tests import get_test_suites, get_test_data, suite_has_test
        except ImportError:
            return None
        for suite in get_test_suites():
            try:
                if not isinstance(get_test_data(suite)[2], str):
                    continue
                if any(suite_has_test(suite, t, skip_inherit=True) for t in self.tests):
                    return suite
            except Exception as e:
                logger.warning(f"WARNING: cannot check share suite {suite}: {e}")
                return suite
        return None

    # ------------------------------------------------------------- build jobs
    def _write_script(self, number, tests, rcfile):
        path = os.path.join(self._work_dir, f"build_{number}.sh")
        ct = self._create_test_cmd([], "--no-run", "-j", str(self._parallel))
        lines = ["#!/bin/bash"] + self._directives + [
            "umask 002",
            f'echo "Build job $SLURM_JOB_ID on $(hostname) at $(date): {len(tests)} tests of {self._test_id}"',
        ]
        if self._setup:
            lines.append(f"source {shlex.quote(self._setup)}")
        lines += [
            f"cd {shlex.quote(os.path.dirname(self._create_test))}",
            f"timeout -s INT -k 120 {self._walltime - self._margin} "
            + " ".join(shlex.quote(a) for a in ct)
            + "".join(f" \\\n    {shlex.quote(t)}" for t in sorted(tests)),
            "rc=$?",
            f"echo $rc > {shlex.quote(rcfile)}.tmp && mv {shlex.quote(rcfile)}.tmp {shlex.quote(rcfile)}",
            'echo "create_test exit $rc at $(date)"',
        ]
        with open(path, "w") as fd:
            fd.write("\n".join(lines) + "\n")
        os.chmod(path, 0o775)
        return path

    def _submit_job(self, tests):
        """Returns 'ok', 'full' or 'error'."""
        self._nsubmitted += 1
        number = self._nsubmitted
        rcfile = os.path.join(self._work_dir, f"build_{number}.rc")
        outfile = os.path.join(self._work_dir, f"build_{number}.out")
        script = self._write_script(number, tests, rcfile)
        cmd = [
            "sbatch", "--parsable", "-q", self._queue, "-N", "1",
            "-t", _hhmmss(self._walltime), "-J", f"build.{self._test_id}.{number}", "-o", outfile,
        ]
        if self._project:
            cmd.append(f"--account={self._project}")
        cmd += self._extra + [script]
        try:
            out = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
            text, rc = out.stdout.strip(), out.returncode
        except (OSError, subprocess.TimeoutExpired) as e:
            text, rc = str(e), -1

        if rc == 0:
            jobid = text.splitlines()[-1].split(";")[0].strip()
            self._jobs[jobid] = _BuildJob(number, tests, rcfile, outfile)
            for test in tests:
                self._assigned[test] += 1
            self._refused_since = None
            self._submit_errors = 0
            logger.info(f"BUILD-SUBMITTED job {jobid} (#{number}): {len(tests)} tests, output {outfile}")
            return "ok"
        if _POLICY_RE.search(text):
            now = time.time()
            if self._refused_since is None:
                self._refused_since = now
                logger.info(f"BUILD: queue '{self._queue}' refused build job (full?), retrying later: {text}")
            elif now - self._refused_since > self._max_pending:
                self._fall_back(f"queue '{self._queue}' refused build jobs for more than {self._max_pending}s")
            return "full"
        self._submit_errors += 1
        logger.warning(f"WARNING: submitting build job failed: {text}")
        if self._submit_errors >= _MAX_BUILD_ERRORS:
            self._fall_back(f"{self._submit_errors} failed build job submissions")
        return "error"

    def _dispatch(self, pool):
        free = self._njobs - len(self._jobs)
        if free <= 0:
            return
        # Never split a build group, nor build it while part of it is still building
        active = set(self._group_of(t) for t in self._active_tests())
        groups = collections.defaultdict(list)
        for test in pool:
            if self._assigned[test] < self._max_attempts and self._group_of(test) not in active:
                groups[self._group_of(test)].append(test)
        if not groups:
            return
        # Deal whole build groups (one model build each) round-robin over the
        # jobs, groups that did not finish before first
        order = sorted(groups.values(), key=lambda g: (-max(self._assigned[t] for t in g), min(g)))
        for chunk in _split(order, free):
            if self._submit_job([t for group in chunk for t in group]) != "ok":
                break

    def _finish(self, jobid, job):
        del self._jobs[jobid]
        try:
            with open(job.rcfile) as fd:
                rc = int(fd.read().strip())
        except (OSError, ValueError):
            rc = None

        from CIME.utils import TESTS_FAILED_ERR_CODE

        if rc is None and job.started is None:
            # Never ran (cancelled while pending, or failed to start)
            for test in job.tests:
                self._assigned[test] -= 1
        interrupted = rc is None or rc in _TIMEOUT_EXIT_CODES
        completed = rc in (0, TESTS_FAILED_ERR_CODE)

        built, failed, left = [], [], []
        for test in job.tests:
            state = self._state(test)
            if state == "built":
                built.append(test)
            elif state == "failed" and completed:
                failed.append(test)
            else:
                left.append(test)
        self._to_submit += built
        self._given_up.update(failed)

        took = "" if job.started is None else f" after {int(time.time() - job.started)}s"
        logger.info(
            f"BUILD-FINISHED job {jobid} (#{job.number}){took}: create_test exit "
            f"{'unknown' if rc is None else rc}{' (interrupted)' if interrupted and job.started else ''}; "
            f"built {len(built)}, failed {len(failed)}, not finished {len(left)}"
        )
        for test in failed:
            logger.info(f"BUILD-FAILED {test} (not retried)")

        if not interrupted and not completed:
            self._broken_jobs += 1
            logger.warning(f"WARNING: build job {jobid} ended unexpectedly, see {job.outfile}")
            if self._broken_jobs >= _MAX_BROKEN_BUILD_JOBS:
                self._fall_back(f"{self._broken_jobs} build jobs ended unexpectedly")

    def _track(self, jobs, listing_time):
        now = time.time()
        by_id = {j.id: j for j in jobs}
        for jobid, job in list(self._jobs.items()):
            sjob = by_id.get(jobid)
            if sjob is None:
                if job.submitted < listing_time:  # gone, not just too new to be listed
                    self._finish(jobid, job)
            elif sjob.state == "R" and job.started is None:
                job.started = now
                logger.info(f"BUILD-STARTED job {jobid} (#{job.number}) after {int(now - job.submitted)}s in the queue")
            elif sjob.state == "PD" and job.started is None and not job.cancelled:
                if now - job.submitted > self._max_pending:
                    self._fall_back(f"build job {jobid} waited more than {self._max_pending}s to start")
                if self._fallback_reason is not None:
                    # Its tests will be built the old way instead
                    job.cancelled = True
                    logger.info(f"BUILD: cancelling pending build job {jobid} (#{job.number})")
                    subprocess.run(["scancel", jobid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ------------------------------------------------------------- submit / fallback
    def _submit_tests(self, pool):
        """Submit built tests to their normal queue with create_test --use-existing."""
        # Hold tests whose shared EXEROOT may still be (re)built by another test
        # of their build group, so that build does not touch a running executable
        busy = self._busy_groups(pool)
        tests = sorted(set(t for t in self._to_submit if self._group_of(t) not in busy))
        self._to_submit = [t for t in self._to_submit if t not in tests]
        if not tests:
            return
        self._handed_off.update(tests)
        self._nsubmit_steps += 1
        log = os.path.join(self._work_dir, f"submit_{self._nsubmit_steps}.log")
        cmd = self._create_test_cmd(tests)
        try:
            with open(log, "w") as fd:
                rc = subprocess.call(
                    cmd, cwd=os.path.dirname(self._create_test), stdout=fd, stderr=subprocess.STDOUT, timeout=3600
                )
        except (OSError, subprocess.TimeoutExpired) as e:
            rc = str(e)
        logger.info(f"SUBMITTED {len(tests)} built tests to their normal queue (create_test exit {rc}, log {log})")

    def _start_fallback(self, tests):
        extra = ["--batch-build"] if self._batch_build else []
        if self._fallback_parallel is not None:
            extra += ["-j", str(self._fallback_parallel)]
        cmd = self._create_test_cmd(tests, *extra)
        self._handed_off.update(tests)
        self._fallback_tests = set(tests)
        self._fallback_log = os.path.join(self._work_dir, "fallback.log")
        logger.warning(
            f"BUILD-FALLBACK: building and submitting {len(tests)} tests with create_test "
            f"({'batch builds' if self._batch_build else 'on this node'}), log {self._fallback_log}"
        )
        with open(self._fallback_log, "a") as fd:
            self._fallback_proc = subprocess.Popen(
                cmd, cwd=os.path.dirname(self._create_test), stdout=fd, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        self._mover.building = False  # the queue is not needed for building any more

    # ------------------------------------------------------------- main step
    def step(self):
        if self.done:
            return
        if self._mover.last_jobs is not None:
            self._track(self._mover.last_jobs, self._mover.last_jobs_time)
        pool = self._pool()  # reads every TestStatus, so once per step
        if self._to_submit:
            self._submit_tests(pool)
        if self._fallback_reason is None:
            self._dispatch(pool)
        if self._jobs:
            return

        # Nothing was dispatched, so the pool is unchanged
        if pool:
            if self._fallback_reason is None:
                if any(self._assigned[t] < self._max_attempts for t in pool):
                    return  # the queue refused the next build job; retry
                self._fall_back(f"{len(pool)} tests still not built after {self._max_attempts} build jobs each")
            self._start_fallback(pool)
            pool = []  # handed off to the fallback

        if self._fallback_proc is not None and self._fallback_proc.poll() is None:
            return
        if self._fallback_proc is not None:
            logger.info(f"BUILD-FALLBACK: create_test finished with code {self._fallback_proc.returncode}")
        if self._to_submit:
            self._submit_tests(pool)
            if self._to_submit:
                return

        self.done = True
        self._mover.building = False
        states = collections.Counter(self._state(t) for t in self.tests)
        logger.info(
            f"BUILD: done: {self._nsubmitted} build jobs; "
            + ", ".join(f"{n} {s}" for s, n in sorted(states.items()))
            + f"; {len(self._given_up)} build failures"
            + (f"; fell back: {self._fallback_reason}" if self._fallback_reason else "")
        )

    def cancel(self):
        """Cancel build jobs and stop the fallback (on signal or timeout)."""
        for jobid in list(self._jobs):
            logger.warning(f"Cancelling build job {jobid}")
            subprocess.run(["scancel", jobid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._jobs = {}
        if self._fallback_proc is not None:
            _kill_process_group(self._fallback_proc)
        self._mover.building = False


###############################################################################
def _kill_process_group(proc):
    ###############################################################################
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass


###############################################################################
def _signal_handler(signum, _):
    ###############################################################################
    global _SIGNAL_RECEIVED
    logger.warning(f"Received signal {signum}, no more jobs will be moved")
    _SIGNAL_RECEIVED = True


###############################################################################
def _add_log_file(log_dir):
    ###############################################################################
    """Also write this script's log to log_dir/JENKINS_MOVER_<date>, group readable."""
    path = os.path.join(log_dir, f"JENKINS_MOVER_{time.strftime('%Y-%m-%d_%H%M%S')}")
    try:
        handler = logging.FileHandler(path)
    except OSError as e:
        logger.warning(f"WARNING: cannot write log file {path}: {e}")
        return None
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logging.getLogger().addHandler(handler)
    try:
        os.chmod(path, 0o664)
    except OSError:
        pass
    logger.info(f"Logging mover progress to {path}")
    return path


###############################################################################
def _run_with_mover(cmd, mover, poll):
    ###############################################################################
    """Run cmd (jenkins_script) to the end, moving jobs meanwhile. Returns its exit code."""
    logger.info("Running: " + " ".join(cmd))
    proc = subprocess.Popen(cmd)
    # jenkins_script and its children get Ctrl-C/Jenkins' signals themselves
    # and clean up their jobs; we just stop moving and wait for them.
    while proc.poll() is None:
        if not _SIGNAL_RECEIVED:
            mover.step()
        deadline = time.time() + poll
        while proc.poll() is None and time.time() < deadline:
            time.sleep(1)
    return proc.returncode


###############################################################################
def _sleep(poll, stop=None):
    ###############################################################################
    deadline = time.time() + poll
    while time.time() < deadline and not _SIGNAL_RECEIVED and not (stop and stop()):
        time.sleep(1)


###############################################################################
def main(argv):
    ###############################################################################
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)

    e3smrepo, jenkins_script = _locate_e3sm()

    import CIME.utils
    from CIME.XML.machines import Machines

    logging.getLogger("CIME").setLevel(logging.WARNING)

    default_baseline = CIME.utils.get_current_branch(repo=e3smrepo)
    if default_baseline is not None:
        default_baseline = default_baseline.replace(".", "_").replace("/", "_")

    args, forwarded = parse_command_line(argv[1:], default_baseline)

    # Same naming as jenkins_generic_job
    machine = Machines(machine=args.machine)
    mach_name = machine.get_machine_name()
    test_suite = args.test_suite or machine.get_value("TESTS")
    if args.jenkins_id is not None:
        test_id_root = args.jenkins_id
    else:
        test_id_root = f"J{args.baseline_name.capitalize()}{test_suite.replace('e3sm_', '').capitalize()}"

    start = time.time()
    _add_log_file(args.mover_log_dir)
    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    if args.mover_build == "jenkins":
        logger.info(
            f"Debug mover for {test_suite} on {mach_name}: test-id {test_id_root}<timestamp>, "
            f"moving from {args.mover_from_qos} to {args.mover_queue}"
        )
        mover = Mover(args, test_id_root, start)
        try:
            rc = _run_with_mover([jenkins_script] + forwarded, mover, args.mover_poll)
        finally:
            mover.unregister()
        logger.info(f"jenkins_script finished with code {rc}; moved {len(mover._moved)} jobs")
        return rc

    return _main_debug_build(args, forwarded, machine, test_suite, test_id_root, start, jenkins_script)


###############################################################################
def _main_debug_build(args, forwarded, machine, test_suite, test_id_root, start, jenkins_script):
    ###############################################################################
    """Set up on this node, build in the mover's queue, submit, then wait with jenkins_script."""
    import CIME.utils
    from CIME.jenkins_generic_job import handle_old_test_data, cleanup_queue

    try:
        timeout = CIME.utils.convert_to_seconds(args.timeout)
    except (ValueError, CIME.utils.CIMEError):
        sys.exit("ERROR: --timeout must be raw seconds or HH:MM:SS")
    deadline = None if timeout == 0 else start + timeout

    def time_left():
        return None if deadline is None else int(deadline - time.time())

    def out_of_time():
        tl = time_left()
        return tl is not None and tl <= 0

    mach_name = machine.get_machine_name()
    compiler = args.compiler or machine.get_default_compiler()
    scratch_root = args.scratch_root or machine.get_value("CIME_OUTPUT_ROOT")
    test_root = os.path.join(scratch_root, "J")
    real_baseline_name = args.override_baseline_name or args.baseline_name
    if args.jenkins_id is not None:
        test_id = f"{test_id_root}{CIME.utils.get_timestamp('%y%m%d_%H%M%S')}"
    else:
        test_id = f"{test_id_root}{CIME.utils.get_timestamp()}"
    create_test = os.path.join(CIME.utils.get_scripts_root(), "create_test")

    logger.info(
        f"Debug build + mover for {test_suite} on {mach_name} ({compiler}): test-id {test_id}, "
        f"building in {args.mover_queue}, moving tests from {args.mover_from_qos} to {args.mover_queue}"
    )
    os.makedirs(test_root, exist_ok=True)

    mover = Mover(args, test_id_root, start, test_id=test_id)
    mover.building = True  # from the start, so other runs keep the queue free for our builds
    builder = None
    archiver = threading.Thread(
        target=handle_old_test_data,
        daemon=True,
        args=(machine, compiler, test_id_root, scratch_root, test_root, test_id),
    )
    archiver.start()

    try:
        #
        # Setup: create and set up all cases on this node
        #
        ct = [
            create_test, test_suite,
            "--test-root", test_root, "-t", test_id,
            "--machine", mach_name, "--compiler", compiler,
            "--no-build",
        ]
        if args.generate_baselines:
            ct += ["-g", "-b", real_baseline_name]
        elif args.baseline_compare:
            ct += ["-c", "-b", real_baseline_name]
        if scratch_root != machine.get_value("CIME_OUTPUT_ROOT"):
            ct.append(f"--output-root={scratch_root}")
        if args.parallel_jobs is not None:
            ct += ["-j", str(args.parallel_jobs)]
        if args.walltime is not None:
            ct += ["--walltime", args.walltime]
        if args.baseline_root is not None:
            ct += ["--baseline-root", args.baseline_root]
        if args.pes_file is not None:
            ct += ["--pesfile", args.pes_file]
        if args.queue is not None:
            ct += ["--queue", args.queue]
        if args.save_timing:
            ct.append("--save-timing")
        if args.driver is not None:
            ct += ["--driver", args.driver]

        logger.info("SETUP: running: " + " ".join(ct))
        setup = subprocess.Popen(ct, cwd=os.path.dirname(create_test), start_new_session=True)
        while setup.poll() is None and not _SIGNAL_RECEIVED and not out_of_time():
            mover.step()
            _sleep(args.mover_poll, lambda: setup.poll() is not None)
        if setup.poll() is None:
            logger.warning("Stopping create_test (setup)")
            _kill_process_group(setup)
        logger.info(f"SETUP: create_test finished with code {setup.returncode}")

        #
        # Build in the queue, submitting tests as they get built
        #
        if not _SIGNAL_RECEIVED and not out_of_time():
            baseline_args = []
            if args.generate_baselines:
                baseline_args = ["-g", "-b", real_baseline_name]
            elif args.baseline_compare:
                baseline_args = ["-c", "-b", real_baseline_name]
            if args.baseline_root is not None:
                baseline_args += ["--baseline-root", args.baseline_root]
            builder = DebugBuilder(
                args, mover, test_root, test_id, mach_name, compiler, create_test, baseline_args
            )
            builder.prepare()
            while not builder.done and not _SIGNAL_RECEIVED and not out_of_time():
                mover.step()
                builder.step()
                if not builder.done:
                    _sleep(args.mover_poll)

        if _SIGNAL_RECEIVED or out_of_time():
            logger.warning("Stopping: " + ("signal received" if _SIGNAL_RECEIVED else "time budget exhausted"))
            if builder is not None:
                builder.cancel()
            mover.building = False
            if _SIGNAL_RECEIVED:
                logger.warning(f"Cancelling outstanding batch jobs for test id {test_id}")
                cleanup_queue(test_root, test_id)
                return CIME.utils.TESTS_FAILED_ERR_CODE

        #
        # Wait for the results and report to CDash (and clean up on timeout),
        # moving test jobs meanwhile
        #
        tl = time_left()
        cmd = [jenkins_script] + forwarded + [
            "--use-existing-test-id", test_id,
            "--timeout", "0" if tl is None else str(max(tl, 1)),
        ]
        logger.info("WAIT: waiting and CDash reporting continue in jenkins_script's JENKINS_<date> log")
        rc = _run_with_mover(cmd, mover, args.mover_poll)
        logger.info(f"jenkins_script finished with code {rc}; moved {len(mover._moved)} jobs")
    finally:
        mover.unregister()

    # Like jenkins_generic_job, give the archiver whatever budget is left
    if archiver.is_alive() and not _SIGNAL_RECEIVED:
        tl = time_left()
        if tl is None or tl > 0:
            logger.info("TEST ARCHIVER: Waiting for archiver thread")
            archiver.join(timeout=tl)
        if archiver.is_alive():
            logger.warning("TEST ARCHIVER: gave up waiting; old test data will be handled by the next run")

    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
