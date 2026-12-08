#!/usr/bin/env python3

"""
Poll the SES Jira project for open bless-test-results tickets and run
bless_test_results for any ticket targeting this machine.

Each ticket's test suites (comma-separated field) each get their own
bless_test_results -t <suite> -f <case> ... invocation.  When all suites
finish the ticket is commented with the command output and transitioned
to Resolved if everything was successful. If there were problems, the ticket
is transitioned to 'Waiting for Customer' and it will not be processed again
until the ticket is manually transitioned back to Open/Waiting for support.
All output/stderr from this tool and bless_test_results will be uploaded to
the ticket.

Jira fields read per ticket:
  "Components"  - must match --machine
  "Description" - comma-separated -> one run per suite (-t). Format is: $job, ${NML|HIST|BOTH}, $regex1, $regex2, ...
                - example: e3sm_developer_next_gnu, BOTH, .*
                - example: e3sm_developer_next_gnu, BOTH, .*F2010.*

This tool does offer an offline mode where the "action" is provided directly.
This can be useful if you are using complex regexes and you want to test them.
"""

import argparse, base64, getpass, io, json, os, socket, ssl, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
import contextlib
import pathlib

JIRA_BASE_URL = "https://e3sm.atlassian.net"
PROJECT_KEY   = "SES"
BLESS_SCRIPT  = "./E3SM/cime/CIME/Tools/bless_test_results"

FIELD_CASES   = "Description"
FIELD_MACHINE = "Components"

JQL = (
    f"project = {PROJECT_KEY} "
    "AND status not in (Resolved, Done, Closed, \"Waiting for Customer\") "
    "ORDER BY created ASC"
)

RESOLVE_TRANSITION_NAMES  = ["resolve this issue", "resolved", "resolve request", "resolve", "done", "close"]
INACTIVE_TRANSITION_NAMES = ["respond to customer", "waiting for customer", "pending", "on hold", "hold", "inactive", "waiting"]

# Fallback root directories (last resort), keyed by lowercase machine name.
# Prefer CIME-derived CIME_OUTPUT_ROOT/J when possible.
MACHINE_ROOTS = {
    "mappy": "/ascldap/users/e3sm-jenkins/acme/scratch/J",
    "pm-cpu": "/pscratch/sd/e/e3smtest/e3sm_scratch/pm-cpu/J",
    "pm-gpu": "/pscratch/sd/e/e3smtest/e3sm_scratch/pm-gpu/J",
    "chrysalis": "/lcrc/group/e3sm2/e3smtest/scratch/chrys/J",
    "improv": "/lcrc/group/e3sm/e3smtest/scratch/improv/J",
}

###############################################################################
class _TeeStream:
###############################################################################
    """
    File-like object that writes to two streams simultaneously.
    Used to capture per-ticket output while still printing to the real stdout.
    """
    def __init__(self, primary, secondary):
        self._primary   = primary
        self._secondary = secondary

    def write(self, data):
        self._primary.write(data)
        self._secondary.write(data)

    def flush(self):
        self._primary.flush()
        self._secondary.flush()

###############################################################################
def _setup_cime_path():
###############################################################################
    """
    Add the CIME Python library to sys.path if not already importable.
    Assumes the E3SM repo (containing cime/) lives two directories above this
    script's repo root (i.e. ../../../E3SM relative to this file).
    """
    try:
        import CIME  # noqa: F401 - already on path
        return True
    except ImportError:
        pass
    # Walk up from this file: .../E3SM_test_scripts/jenkins/bless_poll/jira_bless_poller.py
    # → repo root is 2 levels up, then sibling E3SM/cime holds CIME
    script_dir = pathlib.Path(__file__).resolve().parent
    for candidate in [
        script_dir.parent.parent / "E3SM" / "cime",  # sibling layout
        script_dir.parent.parent.parent / "E3SM" / "cime",  # one level deeper
        pathlib.Path("/E3SM/cime"),  # absolute fallback
    ]:
        if (candidate / "CIME").is_dir():
            sys.path.insert(0, str(candidate))
            try:
                import CIME  # noqa: F401
                print(f"Found E3SM here: {candidate}")
                return True
            except ImportError:
                sys.path.pop(0)
    return False

###############################################################################
def _resolve_root(machine, user=None):
###############################################################################
    """
    Determine the bless root directory for *machine* using the following
    priority order:

    1. CIME: instantiate a Machines object and read CIME_OUTPUT_ROOT, then
       append "J".
    2. MACHINE_ROOTS dict: hard-coded fallback values.
    3. Return None (caller must error out or require --root).

    Pass user if using test results that were run under a different user.
    """
    machine_key = machine.lower()

    # Try CIME
    root = None
    if _setup_cime_path():
        try:
            from CIME.XML.machines import Machines
            m = Machines(machine=machine_key)
            output_root = m.get_value("CIME_OUTPUT_ROOT")
            if output_root:
                print(f"Found working CIME machine {machine_key}")
                root = str(pathlib.Path(output_root) / "J")

        except Exception:
            pass

    # Try hard-coded fallback
    if root is None:
        print("WARNING: Could not import CIME, guessing root")

        if machine_key in MACHINE_ROOTS:
            root = MACHINE_ROOTS[machine_key]
            print(f"Guessing root from MACHINE_ROOTs for {machine_key}")
        else:
            # We must know the root and have no additional ways to guess
            print(f"ERROR: could not determine a root directory for machine {machine}. "
                  f"CIME lookup failed and machine is not in the built-in table "
                  f"({list(MACHINE_ROOTS.keys())}). Use -r/--root to specify one.")
            sys.exit(1)

    # Substitute user if asked to do so
    if user:
        myself = getpass.getuser()
        root = root.replace(myself, user)

    # Inform
    print(f"ROOT IS: {root}")

    return root

###############################################################################
def _ssl_ctx():
###############################################################################
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode    = ssl.CERT_NONE
    return ctx

###############################################################################
def _resolve_token(token):
###############################################################################
    """
    Return the token string. If token is a readable file path, read it from there.
    """
    token = token.strip()
    path  = pathlib.Path(token)
    # Treat it as a file path if it looks like one (absolute, home-relative, or
    # contains a path separator) so we can give a useful error if the file is missing.
    looks_like_path = (
        token.startswith(("/", "~", "./", "../"))
        or os.sep in token
    )
    if looks_like_path:
        resolved = path.expanduser()
        if not resolved.is_file():
            sys.exit(f"Error: --token looks like a file path but '{resolved}' does not exist.")
        return resolved.read_text().strip()
    if path.is_file():
        return path.read_text().strip()
    return token

###############################################################################
def _auth_headers(email, token):
###############################################################################
    creds = base64.b64encode(f"{email.strip()}:{_resolve_token(token)}".encode()).decode()
    return {
        "Authorization": f"Basic {creds}",
        "Content-Type":  "application/json",
        "Accept":        "application/json",
    }

###############################################################################
HTTP_MAX_ATTEMPTS = 3
HTTP_RETRY_DELAY  = 2.0  # seconds

###############################################################################
def _http(method, path, headers, payload=None, params=None,
          max_attempts=HTTP_MAX_ATTEMPTS, retry_delay=HTTP_RETRY_DELAY):
###############################################################################
    """
    Perform a single HTTP request against the Jira API, retrying on any
    failure (HTTP error or network-level error) up to max_attempts times.
    """
    url = f"{JIRA_BASE_URL}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(payload).encode() if payload is not None else None
    req  = urllib.request.Request(url, data=data, headers=headers, method=method)

    for attempt in range(1, max_attempts + 1):
        err = "unknown"
        try:
            with urllib.request.urlopen(req, context=_ssl_ctx()) as resp:
                body = resp.read()
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            err  = RuntimeError(f"HTTP {exc.code} {method} {url}: {body}")
        except urllib.error.URLError as exc:
            err  = RuntimeError(f"Network error {method} {url}: {exc}")
        if attempt < max_attempts:
            print(f"  WARNING: {method} {url} failed "
                  f"(attempt {attempt}/{max_attempts}), retrying in "
                  f"{retry_delay}s: {err}")
            time.sleep(retry_delay)
        else:
            raise err

###############################################################################
def _jira_get(path, headers, params=None):
###############################################################################
    return _http("GET", path, headers, params=params)

###############################################################################
def _jira_post(path, headers, payload):
###############################################################################
    return _http("POST", path, headers, payload=payload)

###############################################################################
def discover_field_ids(headers):
###############################################################################
    """
    Return {display_name: field_id} for every field in the Jira instance.
    """
    return {f["name"]: f["id"] for f in _jira_get("/rest/api/3/field", headers)}

###############################################################################
def search_issues(headers, jql, extra_field_ids):
###############################################################################
    """
    Fetch all issues matching jql, requesting summary + extra_field_ids.
    """
    all_issues, start_at = [], 0
    wanted = ",".join(["summary"] + extra_field_ids)
    while True:
        page  = _jira_get("/rest/api/3/search/jql", headers, {
            "jql": jql, "startAt": start_at, "maxResults": 50, "fields": wanted,
        })
        chunk = page.get("issues", [])
        all_issues.extend(chunk)
        start_at += len(chunk)
        if start_at >= page.get("total", 0):
            break
    return all_issues

###############################################################################
def add_comment(headers, issue_key, text):
###############################################################################
    """
    Post a plain-text comment in Atlassian Document Format.
    If text exceeds 32000 characters (Jira limit), split into multiple comments.
    """
    JIRA_COMMENT_LIMIT = 32000

    if len(text) <= JIRA_COMMENT_LIMIT:
        _jira_post(f"/rest/api/3/issue/{issue_key}/comment", headers, {
            "body": {
                "type": "doc", "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
            }
        })
    else:
        # Split into multiple comments
        total_parts = (len(text) + JIRA_COMMENT_LIMIT - 1) // JIRA_COMMENT_LIMIT
        for part_num, i in enumerate(range(0, len(text), JIRA_COMMENT_LIMIT), 1):
            part = text[i:i + JIRA_COMMENT_LIMIT]
            header = f"[Part {part_num}/{total_parts}]\n\n" if total_parts > 1 else ""
            comment_text = header + part
            _jira_post(f"/rest/api/3/issue/{issue_key}/comment", headers, {
                "body": {
                    "type": "doc", "version": 1,
                    "content": [{"type": "paragraph", "content": [{"type": "text", "text": comment_text}]}],
                }
            })

###############################################################################
# Preferred resolution names, in priority order, when a transition requires a
# resolution field and offers a choice.
PREFERRED_RESOLUTIONS = ["done", "fixed", "resolved", "completed"]
###############################################################################
def _build_transition_fields(issue_key, transition, label):
###############################################################################
    """
    Given a transition dict (from the transitions API expanded with
    transitions.fields), build a 'fields' payload that satisfies any required
    fields on the transition screen.

    Required fields with allowedValues (e.g. resolution) are auto-populated,
    preferring sensible defaults. Required fields that cannot be auto-filled are
    warned about but left out (the POST will likely fail, surfacing the issue).

    Returns a dict suitable for the "fields" key of a transition POST (may be empty).
    """
    fields_meta = transition.get("fields", {}) or {}
    out = {}
    for field_id, meta in fields_meta.items():
        if not meta.get("required"):
            continue
        allowed = meta.get("allowedValues") or []
        if allowed:
            choice = None
            # For resolution-like fields, prefer a sensible default by name.
            names = {(v.get("name") or v.get("value") or "").lower(): v for v in allowed}
            for pref in PREFERRED_RESOLUTIONS:
                if pref in names:
                    choice = names[pref]
                    break
            if choice is None:
                choice = allowed[0]
            if "id" in choice:
                out[field_id] = {"id": choice["id"]}
            elif "name" in choice:
                out[field_id] = {"name": choice["name"]}
            elif "value" in choice:
                out[field_id] = {"value": choice["value"]}
            else:
                out[field_id] = choice
        elif meta.get("hasDefaultValue"):
            # Jira will apply the default; nothing to send.
            continue
        else:
            print(f"  [{issue_key}] WARNING: {label} transition requires field "
                  f"{field_id!r} but it has no allowed values to auto-fill.")
    return out

###############################################################################
def _pick_resolution(headers):
###############################################################################
    """
    Fetch the Jira instance's resolutions and return a {"name": ...} dict for
    the most preferred one (per PREFERRED_RESOLUTIONS), or None if none exist.

    Used as a fallback when a transition requires a resolution but the field is
    not advertised in the transition screen metadata (a common Jira quirk where
    a workflow validator requires resolution without exposing it on a screen).
    """
    try:
        resolutions = _jira_get("/rest/api/3/resolution", headers)
    except RuntimeError as exc:
        print(f"  WARNING: could not fetch resolutions: {exc}")
        return None
    by_name = {(r.get("name") or "").lower(): r.get("name") for r in resolutions}
    for pref in PREFERRED_RESOLUTIONS:
        if pref in by_name:
            return {"name": by_name[pref]}
    # Fall back to the first resolution offered by the instance.
    if resolutions:
        return {"name": resolutions[0].get("name")}
    return None

###############################################################################
def _try_transition_payloads(issue_key, headers, name, tid, attempts, label):
###############################################################################
    """
    POST each (description, payload) in attempts to the transitions endpoint,
    returning True on the first success. Each rejection is logged and the next
    variant is tried. Returns False if every variant is rejected.
    """
    for desc, payload in attempts:
        try:
            print(f"  [{issue_key}] Attempting {label} transition {name!r} "
                  f"(id={tid}) via {desc} with payload: {json.dumps(payload)}")
            _jira_post(f"/rest/api/3/issue/{issue_key}/transitions", headers, payload)
            return True
        except RuntimeError as exc:
            print(f"  [{issue_key}] WARNING: {label} transition {name!r} "
                  f"(id={tid}) via {desc} rejected by Jira: {exc}")
    return False

###############################################################################
def transition_issue(headers, issue_key, transition_names, label="transition"):
###############################################################################
    """
    Try each name in transition_names against the ticket's available transitions.
    Returns the matched name on success, or None if no match was found.

    Required fields on the transition screen (e.g. 'resolution') are discovered
    via expand=transitions.fields and auto-populated before posting. Each
    transition is attempted first with the standard 'fields' form and then, when
    a resolution is present, with the 'update'/SET form that mirrors what the
    Jira web UI sends (some team-managed JSM projects accept the latter when the
    former is rejected). If a transition still fails and we did not send a
    resolution, we retry with a resolution discovered from the instance, since
    workflow validators sometimes require resolution without advertising it.

    If Jira rejects a transition (e.g. "Action NNN is invalid" from workflow
    conditions/validators), fall through to the next matching name rather than
    raising. Transient failures (5xx, network errors) are retried inside _http.
    """
    # Fetch both current status and available transitions to diagnose state-dependent failures.
    try:
        issue = _jira_get(f"/rest/api/3/issue/{issue_key}?fields=status", headers)
        current_status = issue.get("fields", {}).get("status", {}).get("name", "unknown")
        msg = f"  [{issue_key}] Current status: {current_status!r}"
        print(msg, flush=True)
    except RuntimeError as exc:
        msg = f"  [{issue_key}] WARNING: could not fetch current status: {exc}"
        print(msg, flush=True)

    data = _jira_get(f"/rest/api/3/issue/{issue_key}/transitions", headers,
                     params={"expand": "transitions.fields"})
    name_to_transition = {t["name"].lower(): t for t in data.get("transitions", [])}
    attempted = []
    for name in transition_names:
        if name not in name_to_transition:
            continue
        attempted.append(name)
        transition = name_to_transition[name]
        tid        = transition["id"]
        fields     = _build_transition_fields(issue_key, transition, label)
        base       = {"transition": {"id": tid}}

        # Primary attempts: the standard 'fields' form, then the UI-mirroring
        # 'update'/SET form when a resolution is present.
        attempts = []
        if fields:
            payload_fields = dict(base)
            payload_fields["fields"] = fields
            attempts.append(("fields", payload_fields))
            if "resolution" in fields:
                payload_update = dict(base)
                payload_update["update"] = {"resolution": [{"set": fields["resolution"]}]}
                attempts.append(("update/SET resolution", payload_update))
        else:
            attempts.append(("no fields", dict(base)))

        if _try_transition_payloads(issue_key, headers, name, tid, attempts, label):
            return name

        # Fallback: if we never sent a resolution, the workflow may require one
        # without advertising it. Retry with a resolution discovered from the
        # instance, trying both the 'fields' and 'update'/SET forms.
        if "resolution" not in fields:
            resolution = _pick_resolution(headers)
            if resolution is not None:
                print(f"  [{issue_key}] {label} transition {name!r} failed; "
                      f"retrying with resolution={resolution.get('name')!r}.")
                fb_fields = dict(fields)
                fb_fields["resolution"] = resolution
                payload_fb_fields = dict(base)
                payload_fb_fields["fields"] = fb_fields
                payload_fb_update = dict(base)
                payload_fb_update["update"] = {"resolution": [{"set": resolution}]}
                fallback = [
                    ("fields + resolution", payload_fb_fields),
                    ("update/SET resolution", payload_fb_update),
                ]
                if _try_transition_payloads(issue_key, headers, name, tid,
                                            fallback, label):
                    return name
    if attempted:
        print(f"  [{issue_key}] WARNING: no {label} transition succeeded. "
              f"Attempted: {attempted}. Available: {list(name_to_transition.keys())}")
    else:
        print(f"  [{issue_key}] WARNING: no {label} transition found. "
              f"Available: {list(name_to_transition.keys())}")
    return None

###############################################################################
def extract_text_lines(value):
###############################################################################
    """
    Return non-empty lines from a plain-text or Atlassian Document Format field.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [ln.strip() for ln in value.splitlines() if ln.strip()]
    if isinstance(value, dict) and value.get("type") == "doc":
        lines = []
        for block in value.get("content", []):
            for inline in block.get("content", []):
                if inline.get("type") == "text":
                    text = inline.get("text", "").strip()
                    if text:
                        lines.append(text)
        return lines
    return []

###############################################################################
def extract_machine_names(value):
###############################################################################
    """
    Return a lowercase machine name from any Jira field shape.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value.lower()
    if isinstance(value, dict):
        name = value.get("value") or value.get("name") or value.get("displayName", "")
        return name.lower() if name else None
    if isinstance(value, list):
        if value:
            return extract_machine_names(value[0])
        else:
            return None
    return str(value).lower()

###############################################################################
def parse_suite(suite):
###############################################################################
    """
    Parse a suite name of the form $suite_$branch_$compiler into (test_id, compiler).

    The compiler is the last underscore-separated word.
    The branch is the second-to-last word.
    The suite is everything before '_$branch_$compiler' and may itself contain
    underscores.

    The returned test_id mirrors CIME's jenkins_generic_job convention:
    'J' + branch.capitalize() + suite.replace('e3sm_', '').capitalize().
    Only a literal 'e3sm_' prefix is stripped; other prefixes are kept.

    Examples:
      'e3sm_developer_next_gnu'       -> ('JNextDeveloper', 'gnu')
      'e3sm_eamxx_v3_main_oneapi'     -> ('JMainEamxx_v3', 'oneapi')
      'homme_integration_next_intel'  -> ('JNextHomme_integration', 'intel')
    """
    parts = suite.split("_")
    # Need at least: suite, branch, compiler (3 parts)
    if len(parts) < 3:
        raise ValueError(f"Suite name {suite!r} is too short to parse "
                         f"(expected <suite>_<branch>_<compiler>)")

    compiler  = parts[-1]
    branch    = parts[-2]
    suite_id  = "_".join(parts[:-2])
    if suite_id.startswith("e3sm_"):
        suite_id = suite_id[len("e3sm_"):]

    if not suite_id or suite_id == "e3sm":
        raise ValueError(f"Could not extract suite id from suite name {suite!r}")

    test_id = f"J{branch.capitalize()}{suite_id.capitalize()}"
    return test_id, compiler

###############################################################################
def build_bless_cmd(suite, cases, action, root=None, bless_dry_run=False, excludes=None, pes_file=None):
###############################################################################
    """
    Return the bless_test_results argv list for one test suite.
    Parses suite into test_id (-t) and compiler (-c).
    -f (force) is always added once.
    Case regexes are positional arguments; omitted when cases is ["*"] (all cases).
    If root is provided it is passed as -r <root>.
    If excludes is provided, adds --exclude args for each exclude pattern.
    If bless_dry_run is True, --dry-run is appended.
    If pes_file is provided it is passed as --pes-file <pes_file>.
    """
    test_id, compiler = parse_suite(suite)
    cmd = [BLESS_SCRIPT, "-t", test_id, "-c", compiler, "-f"]
    if root:
        cmd += ["-r", root]
    if len(cases) > 1 or (cases[0] not in ["*", ".*"]):
        cmd += [f"'{case}'" for case in cases]
    if excludes:
        cmd.append("--exclude")
        cmd += [f"'{exclude}'" for exclude in excludes]
    if action == "hists":
        cmd.append("--hist-only")
    elif action == "nmls":
        cmd.append("-n")
    if bless_dry_run:
        cmd.append("--dry-run")
    if pes_file:
        cmd += ["--pes-file", pes_file]
    return cmd

###############################################################################
def _invoke_bless(suite, cases, action, root, indent, bless_dry_run=False, excludes=None, pes_file=None):
###############################################################################
    """
    Run bless_test_results for one test suite, using the CIME Python API when
    available and falling back to a subprocess call otherwise.

    bless_dry_run=True passes dry_run=True to the CIME API (or --dry-run to the
    subprocess), so bless identifies what it would change without modifying baselines.

    excludes: list of patterns to exclude from bless (optional).

    Returns True on success.
    """
    test_id, compiler = parse_suite(suite)

    if _setup_cime_path():
        try:
            from CIME.bless_test_results import bless_test_results as cime_bless
            from CIME.utils import CIMEError, configure_logging
            configure_logging(verbose=False, debug=False, silent=False)
            print(f"{indent}CIME import succeeded, invoking as library!")
            print(f"{indent}=============== BLESS_TEST_RESULT OUTPUT BEGINS HERE ==================")
            success = cime_bless(
                baseline_name=None,
                baseline_root=None,
                test_root=root,
                compiler=compiler,
                test_id=test_id,
                namelists_only=(action == "nmls"),
                hist_only=(action == "hists"),
                force=True,
                bless_tests=None if cases == ["*"] else cases,
                exclude=excludes,
                dry_run=bless_dry_run,
                pes_file=pes_file,
            )
            print(f"{indent}=============== BLESS_TEST_RESULT OUTPUT ENDS HERE ==================")
            return success
        except ImportError:
            pass  # CIME found on path but bless_test_results not importable; fall through
        except CIMEError as e:
            print(f"{indent} bless_test_results raised error {e}")
            print(f"{indent}=============== BLESS_TEST_RESULT OUTPUT ENDS HERE ==================")
            return False


    # Subprocess fallback
    print(f"{indent}CIME import failed, invoking through shell!")
    cmd = build_bless_cmd(suite, cases, action, root=root, bless_dry_run=bless_dry_run, excludes=excludes,
                          pes_file=pes_file)
    result = subprocess.run(cmd, capture_output=True, text=True)
    output = (result.stdout + result.stderr).strip()
    if output:
        print(f"{indent}=============== BLESS_TEST_RESULT OUTPUT BEGINS HERE ==================")
        print(output)
        print(f"{indent}=============== BLESS_TEST_RESULT OUTPUT ENDS HERE ==================")
    return result.returncode == 0

###############################################################################
def close_ticket(email, token, ticket_id, comment_text=None, no_transition=False):
###############################################################################
    """
    Close a single ticket by transitioning it to resolved.
    Optionally post a comment first.
    Returns True on success.
    """
    token = _resolve_token(token)
    headers = _auth_headers(email, token)
    ticket_id = ticket_id.upper()

    print(f"Closing ticket {ticket_id}...")

    if comment_text:
        print(f"  Posting comment...")
        add_comment(headers, ticket_id, comment_text)

    if no_transition:
        print(f"  --no-transition: skipping resolve transition.")
        return True

    used = transition_issue(headers, ticket_id, RESOLVE_TRANSITION_NAMES, label="resolve")
    if used:
        print(f"  Closed via transition '{used}'.")
        return True
    else:
        print(f"  WARNING: could not close ticket — no matching transition found.")
        return False

###############################################################################
def dump_transitions(email, token, ticket_id):
###############################################################################
    """
    Diagnostic: print the raw transitions metadata (with required-field info)
    and the instance resolutions for a ticket, so we can see exactly what a
    transition requires. Returns True on success.
    """
    token     = _resolve_token(token)
    headers   = _auth_headers(email, token)
    ticket_id = ticket_id.upper()

    print(f"Dumping transition metadata for {ticket_id} ...")

    # Show current status so we know which workflow node we're transitioning from.
    try:
        issue = _jira_get(f"/rest/api/3/issue/{ticket_id}", headers,
                          params={"fields": "status,resolution"})
        status = issue.get("fields", {}).get("status", {}).get("name")
        resolution = issue.get("fields", {}).get("resolution")
        print(f"  Current status    : {status!r}")
        print(f"  Current resolution: {resolution!r}")
    except RuntimeError as exc:
        print(f"  WARNING: could not fetch issue status: {exc}")

    # Server-authoritative check: does THIS account actually hold the
    # permissions needed to transition/resolve this issue? This distinguishes a
    # permission gap (fix: Jira admin grants the permission) from a workflow
    # validator rejecting an otherwise-permitted transition.
    perm_keys = ["TRANSITION_ISSUES", "RESOLVE_ISSUES", "CLOSE_ISSUES",
                 "EDIT_ISSUES"]
    print("  Permissions:")
    try:
        perms = _jira_get("/rest/api/3/mypermissions", headers,
                          params={"issueKey": ticket_id,
                                  "permissions": ",".join(perm_keys)})
        granted = perms.get("permissions", {})
        for key in perm_keys:
            have = granted.get(key, {}).get("havePermission")
            print(f"    {key:<18}: {have}")
    except RuntimeError as exc:
        print(f"    WARNING: could not fetch permissions: {exc}")

    data = _jira_get(f"/rest/api/3/issue/{ticket_id}/transitions", headers,
                     params={"expand": "transitions.fields"})
    print(json.dumps(data, indent=2))

    print("\nInstance resolutions:")
    try:
        resolutions = _jira_get("/rest/api/3/resolution", headers)
        print(json.dumps(resolutions, indent=2))
    except RuntimeError as exc:
        print(f"  WARNING: could not fetch resolutions: {exc}")
    return True

###############################################################################
def test_connection(email, token):
###############################################################################
    """
    Verify credentials and confirm the required Jira fields are reachable.
    """
    token   = _resolve_token(token)
    headers = _auth_headers(email, token)
    email   = email.strip()

    print(f"Testing connection to {JIRA_BASE_URL} ...")
    print(f"  Email    : {email}")

    # Verify authentication via the /myself endpoint
    try:
        myself = _jira_get("/rest/api/3/myself", headers)
        print(f"  Auth OK  : logged in as {myself.get('displayName')} ({myself.get('emailAddress')})")
    except RuntimeError as exc:
        print(f"  Auth FAIL: {exc}")
        return False

    # Confirm the project exists
    try:
        proj = _jira_get(f"/rest/api/3/project/{PROJECT_KEY}", headers)
        print(f"  Project  : {proj.get('name')} ({PROJECT_KEY}) found")
        return True
    except RuntimeError as exc:
        print(f"  Project FAIL: {exc}")
        return False

###############################################################################
def process_action(action, indent="", dry_run=False, bless_dry_run=False, root=None, pes_file=None):
###############################################################################
    """
    Parse and execute a single bless action string of the form:
      "suite_name, task, case_regex [, case_regex ...] [, -exclude_regex ...]"
    where task is NML, HIST, or BOTH.
    Case regexes starting with "-" are treated as excludes.
    Return True on success.

    dry_run=True  : print the equivalent shell command only; do not invoke bless.
    bless_dry_run : invoke bless_test_results with its own dry-run mode (shows
                    what would be blessed without modifying any baselines).
    """
    TASK_MAP = {"NML": "nmls", "HIST": "hists", "BOTH": "both"}

    parts = [p.strip() for p in action.split(",")]
    if len(parts) < 3:
        print(f"{indent}ERROR: action must have at least 3 comma-separated fields "
              f"(suite, task, case): {action!r}")
        return False

    suite    = parts[0]
    task_raw = parts[1].upper()
    case_parts = parts[2:]

    if task_raw not in TASK_MAP:
        print(f"{indent}ERROR: unknown task {task_raw!r}; expected one of {list(TASK_MAP.keys())}")
        return False

    task = TASK_MAP[task_raw]

    # Separate includes from excludes (excludes start with "-")
    cases = [c for c in case_parts if not c.startswith("-")]
    excludes = [c[1:] for c in case_parts if c.startswith("-")]
    excludes = excludes if excludes else None

    # Parse early so we can validate and display before running
    try:
        cmd = build_bless_cmd(suite, cases, task, root=root, bless_dry_run=bless_dry_run, excludes=excludes,
                              pes_file=pes_file)
    except ValueError as exc:
        print(f"{indent}ERROR: {exc}")
        return False

    if dry_run:
        print(f"{indent}DRY-RUN: {' '.join(cmd)}")
        return True

    label = "BLESS-DRY-RUN" if bless_dry_run else "Running"
    print(f"{indent}{label}: {' '.join(cmd)}")
    success = _invoke_bless(suite, cases, task, root, indent + "  ", bless_dry_run=bless_dry_run, excludes=excludes,
                            pes_file=pes_file)
    if not success:
        print(f"{indent}ERROR: bless_test_results failed for {suite}")
    else:
        print(f"{indent}SUCCESS!")
    return success

###############################################################################
def poll_jira_bless(email, token, machine, dry_run, root, bless_dry_run=False, tickets=None, no_transition=False,
                    pes_file=None):
###############################################################################

    headers = _auth_headers(email, token)
    machine = machine.lower()
    ticket_filter = {t.upper() for t in tickets} if tickets else None

    print(f"Polling {JIRA_BASE_URL} | project: {PROJECT_KEY} | machine: {machine}")

    print("Discovering field IDs...")
    field_map   = discover_field_ids(headers)
    cases_fid   = field_map.get(FIELD_CASES)
    machine_fid = field_map.get(FIELD_MACHINE)

    if not cases_fid:
        sys.exit(f"Error: Jira field '{FIELD_CASES}' not found in the instance.\nAvailable fields: {sorted(field_map.keys())}")
    if not machine_fid:
        sys.exit(f"Error: Jira field '{FIELD_MACHINE}' not found in the instance.\nAvailable fields: {sorted(field_map.keys())}")

    fids   = [fid for fid in [cases_fid, machine_fid] if fid]
    issues = search_issues(headers, JQL, fids)
    print(f"Found {len(issues)} open ticket(s) in {PROJECT_KEY}:")

    # Process each open issue
    processed = 0
    errors = 0
    for issue in issues:
        indent  = "  "
        key     = issue["key"]
        fields  = issue["fields"]
        summary = fields.get("summary", "")
        print(f"{indent}[{key}] {summary}")

        # Apply ticket ID filter if specified
        if ticket_filter and key.upper() not in ticket_filter:
            print(f"{indent}  SKIP: not in ticket filter")
            continue

        # Check issue has machine name match
        indent += "  "
        machine_names = extract_machine_names(fields.get(machine_fid))
        if not machine_names:
            print(f"{indent}SKIP: No machine set")
            continue
        if machine != machine_names:
            print(f"{indent}SKIP: Machine {machine_names} != '{machine}'")
            continue
        else:
            print(f"{indent}FOUND matching ticket: [{key}] {summary}")

        # Get description field
        indent += "  "
        actions = extract_text_lines(fields.get(cases_fid))
        if not actions:
            print(f"{indent}SKIP: No test actions found")
            continue
        else:
            print(f"{indent}FOUND actions: {actions}")

        # Process actions, capturing all output for the Jira comment
        indent += "  "
        ticket_successes = 0
        ticket_errors = 0
        ticket_buf = io.StringIO()
        with contextlib.redirect_stdout(_TeeStream(sys.stdout, ticket_buf)), \
             contextlib.redirect_stderr(_TeeStream(sys.stderr, ticket_buf)):
            for action in actions:
                action = action.strip()
                if action:
                    print(f"{indent}Processing action: {action}")

                    success = process_action(action, indent + "  ", dry_run=dry_run,
                                            bless_dry_run=bless_dry_run, root=root,
                                            pes_file=pes_file)
                    if success:
                        ticket_successes += 1
                    else:
                        ticket_errors += 1

        processed += ticket_successes
        errors    += ticket_errors

        # Close the ticket if every action succeeded and this is a real bless run
        if not dry_run and not bless_dry_run:
            comment = ticket_buf.getvalue().strip()
            if ticket_successes > 0 and ticket_errors == 0:
                add_comment(headers, key, comment if comment else
                            f"Bless completed successfully on {machine} "
                            f"({ticket_successes} action(s) processed).")
                if no_transition:
                    print(f"{indent}[{key}] --no-transition: skipping resolve transition.")
                else:
                    used = transition_issue(headers, key, RESOLVE_TRANSITION_NAMES, label="resolve")
                    if used:
                        print(f"{indent}Closed [{key}] via transition '{used}'.")
                    else:
                        # This would be quite bad as it would lead to continuous attempts to bless.
                        # Perhaps some local workspace FILE is needed to disable the polling
                        print(f"{indent}WARNING: could not close [{key}] — no matching transition found.")
                        ticket_errors += 1

            elif ticket_errors > 0:
                add_comment(headers, key, comment if comment else
                            f"Bless FAILED on {machine} "
                            f"({ticket_errors} action(s) failed). Marking inactive.")
                if no_transition:
                    print(f"{indent}[{key}] --no-transition: skipping inactive transition.")
                else:
                    used = transition_issue(headers, key, INACTIVE_TRANSITION_NAMES, label="inactive")
                    if used:
                        print(f"{indent}Marked [{key}] inactive via transition '{used}'.")
                    else:
                        # This would be quite bad as it would lead to continuous attempts to bless.
                        # Perhaps some local workspace FILE is needed to disable the polling
                        print(f"{indent}WARNING: could not mark [{key}] inactive — no matching transition found.")
                        ticket_errors += 1

    print(f"\nDone. Successfully processed {processed} actions on '{machine}'. There were {errors} errors.")
    return processed >= 0 and errors == 0

###############################################################################
def parse_command_line(args, description):
###############################################################################
    parser = argparse.ArgumentParser(
        usage="""\n{0} --email <email> --token <token> [--machine <name>]
OR
{0} --action "suite, TASK, regexes" [--machine <name>]
OR
{0} --help

\033[1mEXAMPLES:\033[0m
    \033[1;32m# Poll Jira for bless requests on the current machine\033[0m
    > {0} --email you@example.com --token <api-token>

    \033[1;32m# Run a single action directly without Jira\033[0m
    > {0} --action "e3sm_developer_next_gnu, BOTH, ERS*"

    \033[1;32m# Specify a machine name explicitly\033[0m
    > {0} --email you@example.com --token <api-token> --machine mappy

    \033[1;32m# Run as a different user than the user that runs the nightlies\033[0m
    > {0} --email you@example.com --token <api-token> --machine mappy -u e3sm-jenkins

    \033[1;32m# Specify a machine name and ticket explicitly\033[0m
    > {0} --email you@example.com --token <api-token> --machine mappy --tickets SES-4290

    \033[1;32m# Dry-run: print commands without executing or modifying tickets\033[0m
    > {0} --email you@example.com --token <api-token> --dry-run

    \033[1;32m# Less Dry-run: executed btr commands but only in dry-mode. Does not modify tickets\033[0m
    > {0} --email you@example.com --token <api-token> --bless-dry-run

    \033[1;32m# Test credentials and confirm all required Jira fields exist\033[0m
    > {0} --email you@example.com --token <api-token> --test-connection

    \033[1;32m# Test your regex offline. Must run on same machine as nightly\033[0m
    > {0} -a 'e3sm_developer_next_gnu, BOTH, .*F2010.*'

    \033[1;32m# Tell Jira to just close a ticket \033[0m
    > {0} --email=you@example.com --token <api-token> --close-ticket <ticket-id> --comment="Force close from tool"


""".format(pathlib.Path(args[0]).name),
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "-a", "--action",
        default=None,
        metavar="ACTION",
        help='Run a single action directly without polling Jira. '
             'Format: "suite_name, TASK, regex1, regex2, ..." where TASK is NML, HIST, or BOTH. '
             'Example: "e3sm_developer_next_gnu, BOTH, ERS*". '
             'When this option is used --email and --token are not required.',
    )

    parser.add_argument(
        "-e", "--email",
        default=None,
        help="Atlassian account email for Jira authentication. "
             "Required when not using --action. "
             "Get an API token at https://id.atlassian.com/manage-profile/security/api-tokens",
    )

    parser.add_argument(
        "-t", "--token",
        default=None,
        help="Atlassian API token, or a path to a file containing the token. "
             "Required when not using --action.",
    )

    parser.add_argument(
        "-m", "--machine",
        default=os.environ.get("CIME_MACHINE", socket.gethostname()),
        help="Machine name to match against Jira ticket Machine field "
             "(default: $CIME_MACHINE env var, then current hostname).",
    )

    parser.add_argument(
        "-r", "--root",
        default=None,
        help="Root scratch directory passed to bless_test_results via -r. "
             "Defaults to CIME_OUTPUT_ROOT/J (via CIME), then a built-in "
             f"per-machine table (known: {list(MACHINE_ROOTS.keys())}).",
    )

    parser.add_argument(
        "--tickets",
        nargs="+",
        metavar="TICKET_ID",
        default=None,
        help="Limit processing to these specific ticket IDs (e.g. SES-42 SES-43). "
             "By default all open tickets for the machine are processed.",
    )

    parser.add_argument(
        "-n", "--dry-run",
        default=False,
        action="store_true",
        help="Print the equivalent shell command without invoking bless or modifying Jira tickets.",
    )

    parser.add_argument(
        "--bless-dry-run",
        default=False,
        action="store_true",
        help="Invoke bless_test_results in its own dry-run mode: shows what would be blessed "
             "without modifying any baselines or Jira tickets.",
    )

    parser.add_argument(
        "--pes-file",
        default=None,
        metavar="PATH",
        help="Full pathname of an optional pes specification file, passed through to "
             "bless_test_results via --pes-file (used when cases must be created to bless namelists).",
    )

    parser.add_argument(
        "-u", "--user",
        default=None,
        help="Jenkins user name. When the root directory is derived automatically it will "
             "contain the current user's name; this option replaces it with the given value. "
             "Useful when running as a user different from the jenkins account.",
    )

    parser.add_argument(
        "--no-transition",
        default=False,
        action="store_true",
        help="Skip Jira ticket transitions after bless (neither resolve nor mark inactive). "
             "A comment is still posted. Useful for testing without changing ticket state.",
    )

    parser.add_argument(
        "--close-ticket",
        default=None,
        metavar="TICKET_ID",
        help="Close a specific ticket by ID (e.g., SES-42) without running bless. "
             "Optionally post a comment and transition to resolved. "
             "Use with --comment to add a note before closing.",
    )

    parser.add_argument(
        "--comment",
        default=None,
        metavar="TEXT",
        help="Comment text to post to the ticket. Used with --close-ticket.",
    )

    parser.add_argument(
        "--test-connection",
        default=False,
        action="store_true",
        help="Test authentication and confirm all required Jira fields are reachable, then exit.",
    )

    parser.add_argument(
        "--dump-transitions",
        default=None,
        metavar="TICKET_ID",
        help="Diagnostic: print the raw transition metadata (required fields, "
             "allowed values) and instance resolutions for a ticket, then exit.",
    )

    return parser.parse_args(args[1:])

###############################################################################
def _main_func(description):
###############################################################################
    args = parse_command_line(sys.argv, description)

    # Validate: email+token required unless --action
    if not args.action:
        if not args.email or not args.token:
            print("ERROR: --email and --token are required when not using --action.")
            sys.exit(1)

    if args.test_connection:
        success = test_connection(args.email, args.token)
    elif args.dump_transitions:
        success = dump_transitions(args.email, args.token, args.dump_transitions)
    elif args.close_ticket:
        success = close_ticket(args.email, args.token, args.close_ticket,
                              comment_text=args.comment, no_transition=args.no_transition)
    else:
        if args.root is None:
            args.root = _resolve_root(args.machine, user=args.user)

        if args.action:
            success = process_action(args.action, "", dry_run=args.dry_run,
                                     bless_dry_run=args.bless_dry_run, root=args.root,
                                     pes_file=args.pes_file)
        else:
            success = poll_jira_bless(**{k: v for k, v in vars(args).items()
                                         if k not in ("test_connection", "user", "action",
                                                      "close_ticket", "comment", "dump_transitions")})
    sys.exit(0 if success else 1)

###############################################################################
if __name__ == "__main__":
    _main_func(__doc__)
