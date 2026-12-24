#!/usr/bin/env python3
"""
Drop-in replacement for E3SM's jenkins_script that feeds test jobs into a batch
queue with a small per-user job limit (e.g. the Perlmutter "debug" QOS, which
allows 5 submitted / 2 running jobs per user).

It accepts the same arguments as jenkins_script, plus a few --throttle-* options.

How it works
------------
Phase 1: Run create_test with --no-run. Cases are created and built exactly as
         before (including batched builds, which use their own queue). While the
         builds proceed, every test whose build passes is submitted:
           * to the throttled queue (default: debug) as soon as a slot is free,
             if it fits that queue's node and walltime limits, or
           * immediately to its normal queue (default: regular) if it does not
             fit: too many nodes, or a past runtime too close to the queue's
             max walltime.
         Ready tests are fed to the throttled queue longest-first.
         Self-resubmitting tests (RESUBMIT>0, e.g. PET) submit their own
         follow-on jobs, which this script cannot hold back. They are fed to
         the throttled queue only after every other throttled test has been
         submitted, at most --throttle-max-resubmit-tests (default 2) at a
         time, and each holds a slot for every follow-on job until its last job
         finishes, so the queue's job limit is never exceeded. If sbatch
         refuses a job because the queue is full, the test is retried when a
         slot frees up (never failed). If the throttled queue refuses it for any
         other policy reason, it is resubmitted to its default queue.

Phase 2: Run jenkins_script --use-existing-test-id <test-id>, which waits for
         the tests, posts results to CDash, and cancels leftover jobs if it
         times out, exactly as for a normal run. Archiving of old test data
         keeps running in the background meanwhile and is waited for (within
         the time budget) only at the end, as in jenkins_generic_job.

The --timeout budget (default 23:00:00) covers both phases.

Progress of phase 1 (READY/SUBMITTED/STATUS lines) is printed to stdout and
also written to JENKINS_THROTTLE_<date> in --throttle-log-dir (default: the
current directory, i.e. next to jenkins_script's JENKINS_<date> log), so it can
be followed with tail -f by other members of the group.

Example
-------
  throttled_jenkins_job.py -t e3sm_developer --batch-build --compiler=gnu \\
      -O master --baseline-compare
"""

import argparse
import fcntl
import glob
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback

logger = logging.getLogger("throttle")

# Options consumed by this script that must not be forwarded to jenkins_script.
# All of them take a value.
_OWN_OPTIONS = ("--throttle-", "--timeout")

# sbatch error text that means "too many jobs right now, try again later".
# This is temporary, so such a test is retried until a slot frees up and is
# never marked failed. It must not match permanent per-job violations (e.g.
# QOSMaxWallDurationPerJobLimit, QOSMaxNodePerJobLimit), which share the generic
# "Job violates accounting/QOS policy" message and would otherwise retry forever.
_QUEUE_FULL_RE = re.compile(r"(QOS|Assoc)Max(Submit)?Jobs?\w*Limit")

# sbatch error text for other policy violations in the throttled queue. The
# test does not fit that queue, so it is resubmitted to its default queue.
_QOS_POLICY_RE = re.compile(r"Job violates accounting/QOS policy|QOSMax\w*Limit|AssocMax\w*Limit")

# How long we trust our own record of a just-submitted job if squeue hasn't
# shown it yet
_RECENT_SUBMIT_GRACE_SEC = 120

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

    >>> _strip_own_options(["-t", "s", "--timeout", "1", "--throttle-queue=debug", "-O", "m"])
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

    thr = parser.add_argument_group("throttling options (not forwarded to jenkins_script)")
    thr.add_argument(
        "--throttle-queue",
        default="debug",
        help="Queue to feed tests into. Default: %(default)s",
    )
    thr.add_argument(
        "--throttle-max-jobs",
        type=int,
        default=5,
        help="Max jobs this user may have (pending+running) in the throttled queue, "
        "counting jobs from other workflows. Default: %(default)s",
    )
    thr.add_argument(
        "--throttle-max-nodes",
        type=int,
        help="Max nodes for a test to use the throttled queue. "
        "Default: the queue's nodemax from config_batch.xml",
    )
    thr.add_argument(
        "--throttle-walltime",
        help="Walltime for tests in the throttled queue. "
        "Default: the queue's walltimemax from config_batch.xml",
    )
    thr.add_argument(
        "--throttle-runtime-fraction",
        type=float,
        default=0.8,
        help="A test uses the throttled queue only if its last recorded runtime is "
        "at most this fraction of the throttled walltime. Default: %(default)s",
    )
    thr.add_argument(
        "--throttle-unknown-runtime",
        choices=["throttle", "default"],
        default="throttle",
        help="Where to send tests with no recorded runtime. Default: %(default)s",
    )
    thr.add_argument(
        "--throttle-max-resubmit-tests",
        type=int,
        default=2,
        help="Self-resubmitting tests (RESUBMIT>0, e.g. PET) submit their own "
        "follow-on jobs, so they are fed to the throttled queue only after all "
        "other throttled tests, at most this many at a time, with slots held "
        "for their follow-on jobs. 0 sends them to their default queue instead. "
        "Default: %(default)s",
    )
    thr.add_argument(
        "--throttle-poll",
        type=int,
        default=30,
        help="Seconds between status checks. Default: %(default)s",
    )
    thr.add_argument(
        "--throttle-lockfile",
        default=os.path.join(os.path.expanduser("~"), ".e3sm_jenkins_throttle.lock"),
        help="Lock file shared by concurrent throttled jobs of the same user, so "
        "they don't oversubscribe the queue together. Default: %(default)s",
    )
    thr.add_argument(
        "--throttle-log-dir",
        default=os.getcwd(),
        help="Directory for the JENKINS_THROTTLE_<date> log of the build/submit "
        "phase (also printed to stdout). Default: current directory, next to "
        "jenkins_script's JENKINS_<date> log",
    )
    thr.add_argument(
        "--timeout",
        default="23:00:00",
        help="Total time budget for build+submit+wait (HH:MM:SS or seconds, "
        "0 for none). Default: %(default)s",
    )

    # Arguments needed to reproduce jenkins_generic_job's create_test call.
    # Anything not listed here is simply forwarded to jenkins_script.
    jgj = parser.add_argument_group("jenkins_script options used for create_test")
    jgj.add_argument("-g", "--generate-baselines", action="store_true")
    jgj.add_argument("--baseline-compare", action="store_true")
    jgj.add_argument("--batch-build", action="store_true")
    jgj.add_argument("--no-batch", action="store_true", help=argparse.SUPPRESS)
    jgj.add_argument("-b", "--baseline-name", default=default_baseline)
    jgj.add_argument("-B", "--baseline-root")
    jgj.add_argument("-O", "--override-baseline-name")
    jgj.add_argument("-t", "--test-suite")
    jgj.add_argument("-r", "--scratch-root")
    jgj.add_argument("-j", "--parallel-jobs", type=int)
    jgj.add_argument("--walltime")
    jgj.add_argument("-m", "--machine")
    jgj.add_argument("--compiler")
    jgj.add_argument("-q", "--queue", help=argparse.SUPPRESS)
    jgj.add_argument("--save-timing", action="store_true")
    jgj.add_argument("--pes-file")
    jgj.add_argument("--jenkins-id")
    jgj.add_argument("--driver")
    jgj.add_argument("--use-existing-test-id", help=argparse.SUPPRESS)

    args, _ = parser.parse_known_args(argv)

    if args.no_batch:
        parser.error("--no-batch makes no sense for a throttled batch run")
    if args.queue:
        parser.error("--queue conflicts with throttling, use --throttle-queue")
    if args.use_existing_test_id:
        parser.error("--use-existing-test-id: call jenkins_script directly instead")
    if args.baseline_name is None:
        parser.error(
            "Failed to probe baseline name from git branch, please provide -b. "
            "It is needed to form the test-id."
        )
    if args.throttle_max_jobs < 1:
        parser.error("--throttle-max-jobs must be >= 1")
    if args.throttle_max_resubmit_tests < 0:
        parser.error("--throttle-max-resubmit-tests must be >= 0")

    return args, _strip_own_options(argv)


###############################################################################
class _Test(object):
    ###############################################################################
    def __init__(self, case_dir):
        self.case_dir = case_dir
        self.name = os.path.basename(case_dir)
        self.state = "building"  # building -> ready -> submitted | done
        self.throttled = None  # True: throttled queue, False: default queue
        self.est_seconds = None
        self.primary_job = "case.test"
        self.queue_full_retries = 0  # informational only, there is no limit
        self.resubmits = 0  # RESUBMIT of the case: follow-on jobs it submits itself
        self.resub_finished = False  # resubmitting test: all its jobs are done
        self.orig_queue = None  # queue/walltime create_test chose, for fallback
        self.orig_walltime = None


###############################################################################
class Throttler(object):
    ###############################################################################
    def __init__(self, args, test_root, test_id, mach_comp):
        from CIME.utils import convert_to_seconds

        self._convert_to_seconds = convert_to_seconds
        self._glob = os.path.join(test_root, f"*.{mach_comp}.*{test_id}")
        self._queue = args.throttle_queue
        self._max_jobs = args.throttle_max_jobs
        self._max_nodes = args.throttle_max_nodes
        self._walltime = args.throttle_walltime
        self._fraction = args.throttle_runtime_fraction
        self._unknown_to_throttle = args.throttle_unknown_runtime == "throttle"
        self._lockfile = args.throttle_lockfile
        self._user = os.environ.get("USER") or os.getlogin()
        self._limits_resolved = False
        self._queue_known = True

        self._tests = {}  # case_dir -> _Test
        self._recent_submits = {}  # jobid -> time submitted (throttled queue only)
        self._last_summary = None
        self._create_test_done = False
        self._max_resubmit_tests = args.throttle_max_resubmit_tests
        self._step_errors = {}  # part of step() -> last error message

    # ------------------------------------------------------------------ queue
    def _resolve_limits(self, case):
        """Fill in node/walltime limits for the throttled queue from config_batch.xml."""
        if self._limits_resolved:
            return
        self._limits_resolved = True

        env_batch = case.get_env("batch")
        qnodes = env_batch.get_all_queues(name=self._queue)
        if not qnodes:
            self._queue_known = False
            logger.warning(
                f"WARNING: queue '{self._queue}' is not defined for this machine in "
                "config_batch.xml. All tests will go to their default queue."
            )
            return

        specs = env_batch.get_queue_specs(qnodes[0])
        nodemax, walltimemax = specs[1], specs[5]
        if self._max_nodes is None:
            self._max_nodes = nodemax
        if self._walltime is None:
            self._walltime = walltimemax
        if self._walltime is None:
            self._queue_known = False
            logger.warning(
                f"WARNING: no walltime known for queue '{self._queue}', use "
                "--throttle-walltime. All tests will go to their default queue."
            )
            return

        logger.info(
            f"Throttled queue '{self._queue}': max {self._max_jobs} jobs, "
            f"max nodes {self._max_nodes}, walltime {self._walltime}, "
            f"runtime cutoff {int(self._fraction * self._convert_to_seconds(self._walltime))}s"
        )

    def _jobs_in_queue(self):
        """Return the set of this user's job ids in the throttled queue, or None on error."""
        try:
            out = subprocess.run(
                ["squeue", "-h", "-u", self._user, "-q", self._queue, "-o", "%i"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            logger.warning(f"WARNING: squeue failed: {e}")
            return None

        if out.returncode != 0:
            logger.warning(f"WARNING: squeue failed: {out.stderr.strip()}")
            return None

        ids = set(line.strip() for line in out.stdout.splitlines() if line.strip())

        # squeue may lag behind sbatch; count our own very recent submissions too
        now = time.time()
        for jobid, when in list(self._recent_submits.items()):
            if now - when > _RECENT_SUBMIT_GRACE_SEC:
                del self._recent_submits[jobid]
            else:
                ids.add(jobid)

        return ids

    # -------------------------------------------------------------- per test
    def _classify(self, test):
        """Decide which queue a built test should go to."""
        from CIME.case import Case
        from CIME.provenance import get_recommended_test_time_based_on_past
        from CIME.test_status import TestStatus

        test_name = TestStatus(test_dir=test.case_dir).get_name()

        with Case(test.case_dir, read_only=True) as case:
            self._resolve_limits(case)
            test.primary_job = case.get_primary_job()
            num_nodes = case.num_nodes
            resubmit = case.get_value("RESUBMIT") or 0
            baseline_root = case.get_value("BASELINE_ROOT")

        past = get_recommended_test_time_based_on_past(baseline_root, test_name, raw=True)
        test.est_seconds = None if past is None else self._convert_to_seconds(past)

        test.resubmits = resubmit

        reason = None
        if not self._queue_known:
            reason = f"queue '{self._queue}' not usable"
        elif resubmit > 0 and self._max_resubmit_tests == 0:
            reason = f"RESUBMIT={resubmit}, follow-on jobs would not be throttled"
        elif resubmit > 0 and resubmit + 1 > self._max_jobs:
            reason = f"RESUBMIT={resubmit} needs {resubmit + 1} slots > {self._max_jobs}"
        elif self._max_nodes is not None and num_nodes > self._max_nodes:
            reason = f"needs {num_nodes} nodes > {self._max_nodes}"
        elif test.est_seconds is None and not self._unknown_to_throttle:
            reason = "no recorded runtime"
        elif test.est_seconds is not None and test.est_seconds > self._fraction * (
            self._convert_to_seconds(self._walltime)
        ):
            reason = f"last runtime {test.est_seconds}s too close to {self._walltime}"

        test.throttled = reason is None
        est = "unknown" if test.est_seconds is None else f"{test.est_seconds}s"
        if test.throttled and resubmit > 0:
            logger.info(
                f"READY {test.name}: {self._queue} queue after all other {self._queue} "
                f"tests (RESUBMIT={resubmit}, nodes={num_nodes}, last runtime={est})"
            )
        elif test.throttled:
            logger.info(f"READY {test.name}: {self._queue} queue (nodes={num_nodes}, last runtime={est})")
        else:
            logger.info(f"READY {test.name}: default queue ({reason})")

    def _mark_build_only_done(self, test):
        """Tests with the _B option never run; mark them as create_test would."""
        from CIME.test_status import TestStatus, SUBMIT_PHASE, RUN_PHASE, TEST_PASS_STATUS

        with TestStatus(test_dir=test.case_dir) as ts:
            ts.set_status(SUBMIT_PHASE, TEST_PASS_STATUS)
            ts.set_status(RUN_PHASE, TEST_PASS_STATUS)
        logger.info(f"SKIP {test.name}: build-only test, RUN marked PASS")

    @staticmethod
    def _run_in_case(test, cmd):
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=test.case_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        return proc.returncode, proc.stdout

    def _submit(self, test):
        """Submit one test. Return 'ok', 'queue_full' or 'failed'."""
        from CIME.case import Case

        if test.throttled and test.orig_queue is None:
            # Remember what create_test chose, so we can fall back to it
            try:
                with Case(test.case_dir, read_only=True) as case:
                    test.orig_queue = case.get_value("JOB_QUEUE", subgroup=test.primary_job)
                    test.orig_walltime = case.get_value("JOB_WALLCLOCK_TIME", subgroup=test.primary_job)
            except Exception as e:
                logger.warning(f"WARNING: could not read queue for {test.name}, using default queue: {e}")
                test.throttled = False

        if test.throttled:
            stat, out = self._run_in_case(
                test,
                f"./xmlchange --subgroup {test.primary_job} "
                f"JOB_QUEUE={self._queue},JOB_WALLCLOCK_TIME={self._walltime}",
            )
            if stat != 0:
                logger.warning(f"WARNING: xmlchange failed for {test.name}, using default queue:\n{out}")
                test.throttled = False

        stat, out = self._run_in_case(test, "./case.submit --skip-preview-namelist")
        if stat == 0:
            jobid = None
            try:
                with Case(test.case_dir, read_only=True) as case:
                    jobid = case.get_job_info().get(test.primary_job)
            except Exception as e:  # never let bookkeeping kill the run
                logger.warning(f"WARNING: could not read job id for {test.name}: {e}")
            if test.throttled and jobid:
                self._recent_submits[jobid] = time.time()
            queue = self._queue if test.throttled else "default"
            logger.info(f"SUBMITTED {test.name} to {queue} queue, job {jobid}")
            return "ok"

        if test.throttled and _QUEUE_FULL_RE.search(out):
            # The queue was fuller than squeue showed. This is temporary, so keep
            # the test waiting and retry when a slot frees up, however long that
            # takes (bounded by --timeout). case.submit marked SUBMIT FAIL; reset
            # it so the test can be submitted again.
            test.queue_full_retries += 1
            self._reset_submit_status(test)
            logger.info(f"Queue full when submitting {test.name} (refusal {test.queue_full_retries}), will retry")
            return "queue_full"

        if test.throttled and _QOS_POLICY_RE.search(out):
            # Some other limit of the throttled queue that this test can never
            # meet. Send it to its default queue instead of failing it.
            logger.warning(
                f"WARNING: {self._queue} queue refused {test.name} for a reason other "
                f"than the job count, resubmitting to its default queue:\n{out}"
            )
            self._reset_submit_status(test)
            return self._submit_default(test)

        logger.warning(f"WARNING: case.submit FAILED for {test.name}:\n{out}")
        # case.submit normally records SUBMIT FAIL itself, but not if it died
        # before getting that far; make sure the test is not left pending.
        self._mark_submit_failed(test, "case.submit failed")
        return "failed"

    def _reset_submit_status(self, test):
        from CIME.test_status import TestStatus, SUBMIT_PHASE, TEST_PEND_STATUS

        with TestStatus(test_dir=test.case_dir) as ts:
            ts.set_status(SUBMIT_PHASE, TEST_PEND_STATUS)

    def _submit_default(self, test):
        """Restore the queue/walltime create_test picked and submit there."""
        stat, out = self._run_in_case(
            test,
            f"./xmlchange --subgroup {test.primary_job} "
            f"JOB_QUEUE={test.orig_queue},JOB_WALLCLOCK_TIME={test.orig_walltime}",
        )
        if stat != 0:
            logger.warning(f"WARNING: could not restore default queue for {test.name}:\n{out}")
            # SUBMIT was just reset to PEND; mark it failed so phase 2 does not
            # wait for a job that will never be submitted.
            self._mark_submit_failed(test, "could not restore default queue")
            return "failed"
        test.throttled = False
        return self._submit(test)

    def _mark_submit_failed(self, test, reason):
        """
        Ensure a test we give up on is recorded as SUBMIT FAIL. Every 'failed'
        result ends the test's life in this script (_feed marks it done), so a
        leftover SUBMIT PEND would make wait_for_tests wait for it until the
        timeout, or forever with --timeout 0.
        """
        from CIME.test_status import TestStatus, SUBMIT_PHASE, TEST_FAIL_STATUS

        try:
            with TestStatus(test_dir=test.case_dir) as ts:
                if ts.get_status(SUBMIT_PHASE) != TEST_FAIL_STATUS:
                    ts.set_status(SUBMIT_PHASE, TEST_FAIL_STATUS, reason)
        except Exception as e:  # never let bookkeeping kill the run
            logger.warning(f"WARNING: could not mark SUBMIT FAIL for {test.name}: {e}")

    # ---------------------------------------------------------------- update
    def _scan(self, create_test_done):
        """Pick up new tests and advance building tests to ready/done."""
        from CIME.test_status import (
            TestStatus,
            CORE_PHASES,
            MODEL_BUILD_PHASE,
            SUBMIT_PHASE,
            TEST_PASS_STATUS,
            TEST_FAIL_STATUS,
        )
        from CIME.utils import parse_test_name

        for case_dir in glob.glob(self._glob):
            if case_dir not in self._tests and os.path.isdir(case_dir):
                self._tests[case_dir] = _Test(case_dir)

        for test in self._tests.values():
            if test.state != "building":
                continue

            if not os.path.exists(os.path.join(test.case_dir, "TestStatus")):
                if create_test_done:
                    test.state = "done"
                continue

            try:
                ts = TestStatus(test_dir=test.case_dir)
            except Exception:
                continue  # possibly mid-write, try again next time

            if ts.get_status(SUBMIT_PHASE) in (TEST_PASS_STATUS, TEST_FAIL_STATUS):
                test.state = "done"
                continue

            pre_submit = CORE_PHASES[: CORE_PHASES.index(SUBMIT_PHASE)]
            if any(ts.get_status(p) == TEST_FAIL_STATUS for p in pre_submit):
                test.state = "done"
                logger.info(f"FAILED {test.name}: did not build, nothing to submit")
                continue

            if ts.get_status(MODEL_BUILD_PHASE) == TEST_PASS_STATUS:
                case_opts = parse_test_name(ts.get_name())[1]
                if case_opts is not None and "B" in case_opts:
                    self._mark_build_only_done(test)
                    test.state = "done"
                    continue
                try:
                    self._classify(test)
                except Exception as e:
                    logger.warning(f"WARNING: could not inspect {test.name} ({e}), using default queue")
                    test.throttled = False
                test.state = "ready"
            elif create_test_done:
                # create_test exited without finishing this test's build (e.g. it
                # was killed). Fail the pending phase so the wait doesn't hang.
                test.state = "done"
                self._fail_pending_phase(test, ts)

    def _fail_pending_phase(self, test, ts):
        from CIME.test_status import (
            TestStatus,
            CORE_PHASES,
            SUBMIT_PHASE,
            TEST_PEND_STATUS,
            TEST_FAIL_STATUS,
        )

        for phase in CORE_PHASES[: CORE_PHASES.index(SUBMIT_PHASE)]:
            if ts.get_status(phase) == TEST_PEND_STATUS:
                with TestStatus(test_dir=test.case_dir) as wts:
                    wts.set_status(phase, TEST_FAIL_STATUS, "create_test exited before this phase finished")
                logger.info(f"FAILED {test.name}: {phase} never finished")
                return

    def _feed(self):
        """Submit everything we can right now."""
        ready = [t for t in self._tests.values() if t.state == "ready"]

        # Default-queue tests go immediately
        for test in [t for t in ready if not t.throttled]:
            test.state = "submitted" if self._submit(test) == "ok" else "done"

        ready_throttled = [t for t in ready if t.throttled and t.state == "ready"]
        if not ready_throttled:
            # Nothing to feed. Return before touching self._walltime: it is only
            # resolved when the first test finishes building, so it is None until
            # then (e.g. while every build is still queued).
            return

        # Throttled tests, longest first (unknown runtime counts as the max)
        longest = self._convert_to_seconds(self._walltime) if self._walltime else 0

        def by_runtime(tests):
            return sorted(
                tests,
                key=lambda t: longest if t.est_seconds is None else t.est_seconds,
                reverse=True,
            )

        waiting = by_runtime([t for t in ready_throttled if not t.resubmits])

        # Self-resubmitting tests (e.g. PET) go last. Each one submits its
        # follow-on job(s) itself, outside this script's control, so they only
        # start once every other throttled test has been submitted (and no more
        # can turn up), and at most --throttle-max-resubmit-tests are active at
        # once. Each active one also holds back slots for its follow-on jobs.
        resub_waiting = by_runtime([t for t in ready_throttled if t.resubmits])
        others_pending = any(
            t.state == "building" or (t.state == "ready" and t.throttled and not t.resubmits)
            for t in self._tests.values()
        )
        if not self._create_test_done or others_pending:
            resub_waiting = []

        if not waiting and not resub_waiting:
            return

        lock_fd = None
        try:
            try:
                lock_fd = open(self._lockfile, "a")
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            except OSError as e:
                logger.warning(f"WARNING: cannot lock {self._lockfile} ({e}), continuing unlocked")
                lock_fd = None

            jobs = self._jobs_in_queue()
            if jobs is None:
                return

            # Slots that active resubmitting tests may still need for follow-on
            # jobs they have not submitted yet (their current job is already in
            # the squeue count).
            active_resub = [t for t in self._tests.values() if t.resubmits and self._resub_active(t)]
            reserved = sum(self._resub_jobs_left(t) for t in active_resub)
            free = self._max_jobs - len(jobs) - reserved

            for test in waiting:
                if free <= 0 or _SIGNAL_RECEIVED:
                    break
                result = self._submit(test)
                if result == "ok":
                    test.state = "submitted"
                    # Only a job that actually went to the throttled queue uses
                    # a slot; a policy-refused test falls back to its default
                    # queue and is no longer throttled.
                    if test.throttled:
                        free -= 1
                elif result == "queue_full":
                    return
                else:
                    test.state = "done"

            for test in resub_waiting:
                need = test.resubmits + 1  # its own job plus each follow-on
                if (
                    len(active_resub) >= self._max_resubmit_tests
                    or free < need
                    or _SIGNAL_RECEIVED
                ):
                    break
                result = self._submit(test)
                if result == "ok":
                    test.state = "submitted"
                    if test.throttled:
                        free -= need
                        active_resub.append(test)
                elif result == "queue_full":
                    return
                else:
                    test.state = "done"
        finally:
            if lock_fd is not None:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                lock_fd.close()

    def _resub_state(self, test):
        """
        For a submitted, throttled, self-resubmitting test return
        (finished, resubmits_left): finished is True once its last job is done
        (RUN is PASS/FAIL with RESUBMIT back at 0), resubmits_left is how many
        follow-on submissions it has not made yet. Errors count as finished so
        a broken case can never hold slots forever.
        """
        from CIME.case import Case
        from CIME.test_status import TestStatus, RUN_PHASE, TEST_PEND_STATUS

        try:
            with Case(test.case_dir, read_only=True) as case:
                left = case.get_value("RESUBMIT") or 0
            run = TestStatus(test_dir=test.case_dir).get_status(RUN_PHASE)
        except Exception as e:
            logger.warning(f"WARNING: cannot read state of {test.name} ({e}), releasing its slots")
            return True, 0

        # RUN stays PEND between submissions; it only ends PASS/FAIL after the
        # final one, or FAIL early if a submission fails (then no more follow).
        finished = run not in (None, TEST_PEND_STATUS) and (left == 0 or run != "PASS")
        return finished, (0 if finished else left)

    def _resub_active(self, test):
        if test.state != "submitted" or not test.throttled:
            return False
        if test.resub_finished:
            return False
        finished, _ = self._resub_state(test)
        if finished:
            test.resub_finished = True
            logger.info(f"DONE {test.name}: all of its {self._queue} submissions finished")
        return not finished

    def _resub_jobs_left(self, test):
        return self._resub_state(test)[1]

    def _log_summary(self, create_test_done):
        counts = {}
        for t in self._tests.values():
            key = t.state
            if t.state in ("ready", "submitted"):
                key += "_" + ("throttled" if t.throttled else "default")
            counts[key] = counts.get(key, 0) + 1
        resub_waiting = sum(1 for t in self._tests.values() if t.resubmits and t.throttled and t.state == "ready")
        resub_active = sum(1 for t in self._tests.values() if t.resubmits and t.state == "submitted" and t.throttled and not t.resub_finished)
        summary = (
            f"create_test {'finished' if create_test_done else 'running'}; "
            f"tests found={len(self._tests)} building={counts.get('building', 0)} "
            f"waiting_for_{self._queue}={counts.get('ready_throttled', 0)} "
            f"(resubmitting: {resub_waiting} waiting, {resub_active} active) "
            f"submitted_{self._queue}={counts.get('submitted_throttled', 0)} "
            f"submitted_default={counts.get('submitted_default', 0)} "
            f"not_submitted={counts.get('done', 0)}"
        )
        if summary != self._last_summary:
            logger.info(f"STATUS: {summary}")
            self._last_summary = summary

    def all_settled(self):
        """
        True once every test is submitted or given up on. All submissions are
        then made except follow-on jobs of resubmitting tests, which they make
        themselves; phase 2 waits for those.
        """
        return all(t.state in ("submitted", "done") for t in self._tests.values())

    def resubmits_active(self):
        """
        True while a throttled self-resubmitting test still has jobs to run.
        Phase 1 stays alive until they finish so their progress is logged and
        a later submission can still be counted against the queue limit.
        """
        return any(t.resubmits and self._resub_active(t) for t in self._tests.values())

    def step(self, create_test_done):
        """
        One poll. The parts are independent so a failure in one (e.g. a bug in
        _feed) cannot also hide progress: tests are still scanned and the STATUS
        line still written. The first failure of each part is logged with its
        traceback, later identical ones as a one-line warning.
        """
        self._create_test_done = create_test_done
        for name, part in (
            ("scan", lambda: self._scan(create_test_done)),
            ("feed", self._feed),
            ("summary", lambda: self._log_summary(create_test_done)),
        ):
            try:
                part()
            except Exception as e:  # keep going; a transient FS hiccup must not kill the run
                msg = f"{type(e).__name__}: {e}"
                if self._step_errors.get(name) != msg:
                    self._step_errors[name] = msg
                    logger.warning(f"WARNING: throttler {name} failed: {msg}\n{traceback.format_exc()}")
                else:
                    logger.warning(f"WARNING: throttler {name} failed again: {msg}")
            else:
                self._step_errors.pop(name, None)


###############################################################################
def _signal_handler(signum, _):
    ###############################################################################
    global _SIGNAL_RECEIVED
    logger.warning(f"Received signal {signum}, cleaning up")
    _SIGNAL_RECEIVED = True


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
def _add_log_file(log_dir):
    ###############################################################################
    """
    Also write this script's own log messages (not create_test's output) to
    log_dir/JENKINS_THROTTLE_<date>, readable by the group, so the progress of
    the build/submit phase can be followed with tail -f by other group members.
    """
    path = os.path.join(log_dir, f"JENKINS_THROTTLE_{time.strftime('%Y-%m-%d_%H%M%S')}")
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
    logger.info(f"Logging build/submit progress to {path}")
    return path


###############################################################################
def main(argv):
    ###############################################################################
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout
    )

    e3smrepo, jenkins_script = _locate_e3sm()

    import CIME.utils
    from CIME.XML.machines import Machines
    from CIME.jenkins_generic_job import handle_old_test_data, cleanup_queue

    logging.getLogger("CIME").setLevel(logging.WARNING)

    default_baseline = CIME.utils.get_current_branch(repo=e3smrepo)
    if default_baseline is not None:
        default_baseline = default_baseline.replace(".", "_").replace("/", "_")

    args, forwarded = parse_command_line(argv[1:], default_baseline)

    try:
        timeout = CIME.utils.convert_to_seconds(args.timeout)
    except (ValueError, CIME.utils.CIMEError):
        sys.exit("ERROR: --timeout must be raw seconds or HH:MM:SS")
    start = time.time()
    deadline = None if timeout == 0 else start + timeout

    def time_left():
        return None if deadline is None else int(deadline - time.time())

    # Mirror jenkins_generic_job's naming so old-test archiving and CDash work as before
    machine = Machines(machine=args.machine)
    mach_name = machine.get_machine_name()
    compiler = args.compiler or machine.get_default_compiler()
    test_suite = args.test_suite or machine.get_value("TESTS")
    scratch_root = args.scratch_root or machine.get_value("CIME_OUTPUT_ROOT")
    test_root = os.path.join(scratch_root, "J")
    real_baseline_name = args.override_baseline_name or args.baseline_name

    if args.jenkins_id is not None:
        test_id_root = args.jenkins_id
        test_id = f"{test_id_root}{CIME.utils.get_timestamp('%y%m%d_%H%M%S')}"
    else:
        test_id_root = f"J{args.baseline_name.capitalize()}{test_suite.replace('e3sm_', '').capitalize()}"
        test_id = f"{test_id_root}{CIME.utils.get_timestamp()}"

    _add_log_file(args.throttle_log_dir)
    logger.info(f"Throttled Jenkins job: suite={test_suite} machine={mach_name} compiler={compiler} test-id={test_id}")

    os.makedirs(scratch_root, exist_ok=True)
    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    archiver = threading.Thread(
        target=handle_old_test_data,
        daemon=True,
        args=(machine, compiler, test_id_root, scratch_root, test_root, test_id),
    )
    archiver.start()

    #
    # Phase 1: create and build with --no-run, feed test jobs to the queues
    #
    ct = [
        os.path.join(CIME.utils.get_scripts_root(), "create_test"),
        test_suite,
        "--test-root", test_root,
        "-t", test_id,
        "--machine", mach_name,
        "--compiler", compiler,
        "--no-run",
    ]
    if args.generate_baselines:
        ct += ["-g", "-b", real_baseline_name]
    elif args.baseline_compare:
        ct += ["-c", "-b", real_baseline_name]
    if scratch_root != machine.get_value("CIME_OUTPUT_ROOT"):
        ct.append(f"--output-root={scratch_root}")
    if args.batch_build:
        ct.append("--batch-build")
    if args.parallel_jobs is not None:
        ct += ["-j", str(args.parallel_jobs)]
    if args.walltime is not None:
        ct += ["--walltime", args.walltime]
    if args.baseline_root is not None:
        ct += ["--baseline-root", args.baseline_root]
    if args.pes_file is not None:
        ct += ["--pesfile", args.pes_file]
    if args.save_timing:
        ct.append("--save-timing")
    if args.driver is not None:
        ct += ["--driver", args.driver]

    logger.info("Running: " + " ".join(ct))
    create_test = subprocess.Popen(ct, cwd=CIME.utils.get_scripts_root(), start_new_session=True)

    throttler = Throttler(args, test_root, test_id, f"{mach_name}_{compiler}")
    timed_out = False
    while True:
        create_test_done = create_test.poll() is not None
        try:
            throttler.step(create_test_done)
        except Exception as e:  # keep going; a transient FS hiccup must not kill the run
            logger.warning(f"WARNING: throttler step failed: {e}")

        if _SIGNAL_RECEIVED:
            break
        tl = time_left()
        if tl is not None and tl <= 0:
            logger.warning("TIMEOUT: time budget exhausted while building/submitting")
            timed_out = True
            break
        if create_test_done and throttler.all_settled() and not throttler.resubmits_active():
            break
        time.sleep(args.throttle_poll)

    if create_test.poll() is None:
        logger.warning("Stopping create_test")
        _kill_process_group(create_test)
    else:
        logger.info(f"create_test finished with code {create_test.returncode}")

    if _SIGNAL_RECEIVED:
        logger.warning(f"Cancelling outstanding batch jobs for test id {test_id}")
        cleanup_queue(test_root, test_id)
        return CIME.utils.TESTS_FAILED_ERR_CODE

    #
    # Phase 2: wait for results, report to CDash (and clean up on timeout).
    #
    # Do not wait for the archiver first: on a busy scratch area it can take
    # many hours, which would delay waiting/reporting by that much. It only
    # touches cases from *older* test-ids, so it is safe to let it keep running
    # while jenkins_script waits on this test-id (jenkins_script does not start
    # its own archiver in --use-existing-test-id mode).
    #
    tl = time_left()
    phase2_timeout = "0" if tl is None else str(max(tl, 1))
    cmd = [jenkins_script] + forwarded + [
        "--use-existing-test-id", test_id,
        "--timeout", phase2_timeout,
    ]
    logger.info("Build/submit phase done. Waiting and CDash reporting continue in jenkins_script's JENKINS_<date> log")
    logger.info("Running: " + " ".join(cmd))
    rc = subprocess.call(cmd)

    # Like jenkins_generic_job, give the archiver whatever budget is left at the
    # end. If it does not finish, the daemon thread is dropped at exit; old data
    # it did not get to is handled by the next run.
    if archiver.is_alive() and not timed_out and not _SIGNAL_RECEIVED:
        tl = time_left()
        if tl is None or tl > 0:
            logger.info("TEST ARCHIVER: Waiting for archiver thread")
            archiver.join(timeout=tl)
        if archiver.is_alive():
            logger.warning(
                "TEST ARCHIVER: gave up waiting for the archiver; old test data "
                "may be left partially archived and will be retried next run"
            )
        else:
            logger.info("TEST ARCHIVER: archiver finished")

    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
