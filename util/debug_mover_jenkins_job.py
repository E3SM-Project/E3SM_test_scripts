#!/usr/bin/env python3
"""
Drop-in replacement for E3SM's jenkins_script that lets test jobs use a small
per-user queue (e.g. the Perlmutter "debug" QOS, 5 submitted / 2 running jobs
per user) in addition to their normal queue (e.g. "regular").

It accepts the same arguments as jenkins_script, plus a few --mover-* options.

How it works
------------
jenkins_script runs exactly as usual: create_test creates, builds and submits
every test to its normal queue, waits for the results and posts them to CDash.

Alongside it, a mover loop checks the queue every --mover-poll seconds. Pending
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
slots fairly: candidates from all of them are kept in a state file next to
--mover-lockfile, and free slots always go to the job that was submitted
first, whichever run it belongs to.

Slurm refuses the update atomically when the queue is full (nothing about the
job changes), so a refused move is simply retried later.

Progress (CANDIDATE/STAY/MOVED/STATUS lines) is printed to stdout and written
to JENKINS_MOVER_<date> in --mover-log-dir (default: the current directory,
next to jenkins_script's JENKINS_<date> log).

Example
-------
  debug_mover_jenkins_job.py -t e3sm_developer --batch-build --compiler=gnu \\
      -O master --baseline-compare
"""

import argparse
import calendar
import fcntl
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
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

    # Arguments needed to know the test-id that jenkins_generic_job will use.
    # Everything is forwarded to jenkins_script.
    jgj = parser.add_argument_group("jenkins_script options used to find the test-id")
    jgj.add_argument("-b", "--baseline-name", default=default_baseline)
    jgj.add_argument("-t", "--test-suite")
    jgj.add_argument("-m", "--machine")
    jgj.add_argument("--compiler")
    jgj.add_argument("--jenkins-id")
    jgj.add_argument("--no-batch", action="store_true", help=argparse.SUPPRESS)
    jgj.add_argument("--use-existing-test-id", help=argparse.SUPPRESS)

    args, _ = parser.parse_known_args(argv)

    if args.no_batch:
        parser.error("--no-batch makes no sense with the mover")
    if args.use_existing_test_id:
        parser.error("--use-existing-test-id: call jenkins_script directly instead")
    if args.baseline_name is None and args.jenkins_id is None:
        parser.error(
            "Failed to probe baseline name from git branch, please provide -b. "
            "It is needed to form the test-id."
        )
    if args.mover_max_jobs < 1:
        parser.error("--mover-max-jobs must be >= 1")
    if args.mover_runtime_history < 1:
        parser.error("--mover-runtime-history must be >= 1")

    return args, _strip_own_options(argv)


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
    def __init__(self, args, test_id_root, start_time):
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
        self.test_id = None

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
            jobs = self._squeue()
            if jobs is None:
                return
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

            # Fill free slots, oldest submission first across all runs
            in_queue = sum(1 for j in jobs if j.qos == self._queue)
            free = self._max_jobs - in_queue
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
                state["jobs"] = {k: v for k, v in state["jobs"].items() if v.get("owner") != self._me}
                self._write_state(state)
            finally:
                lock.close()
        except Exception as e:
            logger.warning(f"WARNING: could not unregister from {self._statefile}: {e}")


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

    # Same test-id root as jenkins_generic_job
    machine = Machines(machine=args.machine)
    test_suite = args.test_suite or machine.get_value("TESTS")
    if args.jenkins_id is not None:
        test_id_root = args.jenkins_id
    else:
        test_id_root = f"J{args.baseline_name.capitalize()}{test_suite.replace('e3sm_', '').capitalize()}"

    start = time.time()
    _add_log_file(args.mover_log_dir)
    logger.info(
        f"Debug mover for {test_suite} on {machine.get_machine_name()}: test-id {test_id_root}<timestamp>, "
        f"moving from {args.mover_from_qos} to {args.mover_queue}"
    )

    mover = Mover(args, test_id_root, start)

    cmd = [jenkins_script] + forwarded
    logger.info("Running: " + " ".join(cmd))
    proc = subprocess.Popen(cmd)

    # jenkins_script and its children get Ctrl-C/Jenkins' signals themselves
    # and clean up their jobs; we just stop moving and wait for them.
    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    try:
        while proc.poll() is None:
            if not _SIGNAL_RECEIVED:
                mover.step()
            deadline = time.time() + args.mover_poll
            while proc.poll() is None and time.time() < deadline:
                time.sleep(1)
    finally:
        mover.unregister()

    logger.info(f"jenkins_script finished with code {proc.returncode}; moved {len(mover._moved)} jobs")
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv))
