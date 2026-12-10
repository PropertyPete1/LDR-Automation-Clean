"""
state_sync.py — pull/push the encrypted state DB, with compare-and-swap.

The six workflows in .github/workflows each pull this file at the start of a job
and push it back at the end. Before #9 the push was an unconditional whole-file
overwrite: no compare-and-swap, no merge. Any workflow that pulled before a
sibling's push and finished after it silently threw away everything the sibling
had written, and both pushes reported success. On 2026-08-11 that happened twice
in one day — Daily Automation's 150 pond sends, then the repair rebuilding them,
clobbered by Reply Detection #459 four minutes after the backfill reported
success. Nothing in the system noticed either time.

Cadences guarantee the overlap and cannot be serialised away: Speed-to-Lead runs
every five minutes and is the 30/60-minute new-lead promise, so it cannot be
parked behind a shared concurrency group for the two hours the daily run may
hold it (candidate fix 1 in #9, rejected there and here).

─────────────────────────────────────────────────────────────────────────────
THE PROTOCOL

pull   fetch `state`, remember the BLOB SHA the DB came from (the baseline),
       decrypt to the DB path.

push   1. fetch `state` and read the blob SHA on it NOW.
       2. if it differs from the baseline, the branch moved while this job was
          running: decrypt what is there and merge it into our file
          (state_merge.py), then adopt that SHA as the baseline.
       3. build the commit with plumbing against a temporary index and push it
          with the fetched tip as its parent. Git's own fast-forward check is
          the compare-and-swap: if anything landed between step 1 and the push,
          the push is REJECTED and we go round again — re-fetching, re-merging
          on top of the newer state, rebuilding.
       4. out of attempts → exit 1, loudly. Never a force push: overwriting the
          branch is the bug, not the recovery.

Two properties follow, and tests/test_state_sync.py asserts both against real
git repositories: a push either carries the rows that were on the branch or it
fails, and a run's own rows are never dropped by a sibling's push.

The commit is built with `git hash-object` / `git write-tree` / `git commit-tree`
— the same plumbing publish-telemetry uses — so HEAD, the current branch and the
working tree are never touched. The old push did `git checkout -f state`, which
left the job standing on a branch that holds nothing but the encrypted blob (no
.github/, so no local composite action could be loaded after it) and which could
be refused outright by one modified tracked file. Neither is possible now.

The encryption is unchanged: AES-256-CBC through openssl with PBKDF2, keyed by
STATE_ENCRYPTION_KEY, read from the environment as STATE_KEY so the passphrase
never appears in a command line or in a run log. Only the encrypted blob is ever
written to the branch, and the plaintext DB never leaves the runner.

─────────────────────────────────────────────────────────────────────────────
COMPRESSED AT REST (2026-11-09)

GitHub refuses any file over 100 MiB. The encrypted DB grew from ~14 MB
(2026-08-24) to 104,763,424 bytes, 94 KB under that limit, and from then on
any push that added real rows was declined by GitHub's pre-receive hook. Every
Daily Automation run from at least 2026-10-30 to 2026-11-08 ended with "State DB
push failed after 6 attempts. This run's rows were NOT persisted": the 11-08
run's merged DB was 108,163,104 bytes. Small pushes (Reply Detection with
nothing new) still fit, so the branch kept moving while every day's sends,
opt-out ledger rows and cadence clocks were lost, and Reply Detection then found
"no recent bot emails" to watch.

So the push now gzips the DB before encrypting it, and the pull reads BOTH
forms: a decrypted payload that starts with the SQLite header is the old
uncompressed blob (every commit already on the branch), one that starts with
the gzip header is the new one. Nothing on the branch is rewritten, so every
earlier state commit stays a readable backup. A payload that is neither is
refused rather than written over the DB. A push whose blob would still be over
MAX_BLOB_BYTES fails in plain words before it is sent, and a refusal by the
remote that is not a lost race is reported as such and not retried.

Before packing, the DB is opened (which rolls back a hot journal left by a run
the job timeout killed mid-write) and must pass quick_check. One that opens but
fails it is refused unless the DB already on the branch fails it too: every job
pulls the same DB, so damage that is already there is in every run's copy, and
refusing those pushes would lose every run's rows while protecting nothing.
The rule is "never make the branch worse". The pull runs the same check and
says so in the log, without failing.
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import os
import shutil
import sqlite3
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Optional, Sequence

from .state_merge import MergeError, format_summary, merge_databases

#: Where the encrypted DB lives on the `state` branch. The branch holds this and
#: nothing else.
BLOB_PATH = "pond-nurture-bot/data/fub_automation.sqlite3.enc"
#: The decrypted DB, relative to the repository root (the workflows' cwd).
DB_PATH = "pond-nurture-bot/data/fub_automation.sqlite3"
STATE_BRANCH = "state"
BASELINE_FILENAME = "state-sync-baseline"
#: Six attempts at ~one round trip each. A push loses the race only to a
#: sibling that pushed in the last second or two; needing seven in a row would
#: mean something is badly wrong and a loud failure is the right answer.
PUSH_ATTEMPTS = 6

ENCRYPT_ARGS = ("-aes-256-cbc", "-pbkdf2")

#: GitHub's hard per-file limit. A push carrying a bigger blob is declined by
#: its pre-receive hook, every time, however often it is retried.
GITHUB_FILE_LIMIT_BYTES = 100 * 1024 * 1024
#: Refuse a little under GitHub's limit, so the failure is ours and says why.
MAX_BLOB_BYTES = 95 * 1024 * 1024
#: The first bytes of the decrypted payload say which form it is.
SQLITE_HEADER = b"SQLite format 3\x00"
GZIP_HEADER = b"\x1f\x8b"
#: Warn, and still push, once the blob passes this: room to prune or VACUUM
#: before MAX_BLOB_BYTES stops the pushes. Raw growth was ~1.2 MB a day in 2026.
WARN_BLOB_BYTES = 60 * 1024 * 1024
#: Remote refusals that are not a lost race: retrying cannot change them. This
#: is GitHub's own wording for an oversized file, and deliberately NOT the bare
#: "pre-receive hook declined" that git prints for ANY failing hook, so a hook
#: failure that is not about size keeps its retries.
PERMANENT_REFUSALS = ("gh001", "large files detected", "file size limit")


class StateSyncError(RuntimeError):
    """Anything that must stop a push rather than push the wrong bytes."""


def log(message: str) -> None:
    print(f"[state-sync] {message}", flush=True)


def _why(output: str) -> str:
    """The line(s) of a git failure worth putting in a run log.

    The remote's own explanation (`remote: error: ...`, e.g. GitHub's file size
    refusal) comes first when there is one; the bare `! [remote rejected] ...
    (pre-receive hook declined)` line alone hides the reason.
    """
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    remote_errors = [line for line in lines if line.lower().startswith("remote: error")]
    rejections = [line for line in lines if "reject" in line.lower()]
    picked = remote_errors[-2:] + rejections[-1:]
    return " | ".join(picked) if picked else (lines or ["no output"])[-1]


def _is_permanent_refusal(output: str) -> bool:
    lowered = output.lower()
    return any(marker in lowered for marker in PERMANENT_REFUSALS)


# ── git ──────────────────────────────────────────────────────────────────────


def git(repo: Path, *args: str, check: bool = True, binary: bool = False, index: Optional[Path] = None):
    """Run git in `repo`. Returns (returncode, output).

    On success `output` is stdout; on failure it is stderr, because the only
    thing a caller wants from a failed git command is the reason — a rejected
    push says why on stderr and nothing at all on stdout.
    """
    env = dict(os.environ)
    # commit-tree needs an identity and must not depend on repo config, which
    # this module deliberately never writes.
    env.setdefault("GIT_AUTHOR_NAME", "github-actions[bot]")
    env.setdefault("GIT_AUTHOR_EMAIL", "github-actions[bot]@users.noreply.github.com")
    env["GIT_COMMITTER_NAME"] = env["GIT_AUTHOR_NAME"]
    env["GIT_COMMITTER_EMAIL"] = env["GIT_AUTHOR_EMAIL"]
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    proc = subprocess.run(
        ["git", *args], cwd=str(repo), env=env, capture_output=True, check=False,
    )
    if check and proc.returncode != 0:
        raise StateSyncError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    if binary:
        return proc.returncode, proc.stdout
    stream = proc.stdout if proc.returncode == 0 else (proc.stderr or proc.stdout)
    return proc.returncode, stream.decode("utf-8", "replace").strip()


def fetch_state(repo: Path) -> Optional[str]:
    """Fetch the state branch TIP. Returns its commit SHA, or None if it has none.

    Forced into a remote-tracking ref of its own: a local `state` branch would
    be refused on divergence, and this must never depend on the checkout's
    refspec (actions/checkout fetches only the branch the run started from).

    --depth=1, and it is not an optimisation — it is what keeps the intraday
    jobs alive. Every push to `state` adds a ~14 MB AES blob that git cannot
    delta-compress, ~50 of them a day, so a FULL fetch downloads the entire
    blob history: it crossed 9 minutes by 2026-08-24 (43 in a bad case) and on
    2026-08-25 it blew straight through Speed-to-Lead's 10-minute job timeout,
    killing every business-hours run — which is how Jose Brito's 30/60-minute
    escalation silently never fired. The protocol only ever reads the tip
    (pull decrypts it, push parents on it), so one commit is all that is
    needed, at a constant ~14 MB.
    """
    rc, _ = git(
        repo, "fetch", "--no-tags", "--depth=1", "origin",
        f"+refs/heads/{STATE_BRANCH}:refs/remotes/origin/{STATE_BRANCH}",
        check=False,
    )
    if rc != 0:
        return None
    rc, sha = git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{STATE_BRANCH}", check=False)
    return sha if rc == 0 and sha else None


def state_blob_sha(repo: Path, commit: Optional[str]) -> Optional[str]:
    """The SHA of the encrypted DB blob on `commit`, or None if it has none."""
    if not commit:
        return None
    rc, sha = git(repo, "rev-parse", "--verify", f"{commit}:{BLOB_PATH}", check=False)
    return sha if rc == 0 and sha else None


def remote_state_exists(repo: Path) -> Optional[bool]:
    """Does origin have a `state` branch? None = the remote could not be asked."""
    rc, out = git(
        repo, "ls-remote", "--heads", "origin", f"refs/heads/{STATE_BRANCH}", check=False)
    if rc != 0:
        return None
    return bool(out)


# ── openssl ──────────────────────────────────────────────────────────────────


def _openssl(*args: str) -> None:
    if "STATE_KEY" not in os.environ:
        raise StateSyncError("STATE_KEY is not set — cannot encrypt or decrypt the state DB")
    proc = subprocess.run(
        ["openssl", "enc", *ENCRYPT_ARGS, *args, "-pass", "env:STATE_KEY"],
        capture_output=True, check=False,
    )
    if proc.returncode != 0:
        raise StateSyncError(
            "openssl enc failed: " + proc.stderr.decode("utf-8", "replace").strip())


def encrypt(db_path: Path, out_path: Path) -> None:
    """gzip the DB, then encrypt it. Always writes the compressed form."""
    with tempfile.TemporaryDirectory() as tmp:
        packed = Path(tmp) / "state.sqlite3.gz"
        with open(db_path, "rb") as src, open(packed, "wb") as raw:
            # mtime=0 and no filename: the same DB always packs to the same bytes.
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as gz:
                shutil.copyfileobj(src, gz, 1024 * 1024)
        _openssl("-in", str(packed), "-out", str(out_path))


def decrypt(enc_path: Path, out_path: Path) -> None:
    """Decrypt a state blob of EITHER form into a plain SQLite file at out_path.

    Old blobs (every commit before 2026-11-09) decrypt straight to a SQLite file;
    new ones decrypt to a gzip stream of it. Anything else is refused and
    out_path is left untouched, so a bad blob can never replace a good DB.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        plain = Path(tmp) / "state.plain"
        _openssl("-d", "-in", str(enc_path), "-out", str(plain))
        with open(plain, "rb") as fh:
            head = fh.read(len(SQLITE_HEADER))
        staged = Path(tmp) / "state.sqlite3"
        if head.startswith(GZIP_HEADER):
            try:
                with gzip.open(plain, "rb") as gz, open(staged, "wb") as dst:
                    shutil.copyfileobj(gz, dst, 1024 * 1024)
            except (OSError, EOFError, zlib.error) as exc:
                raise StateSyncError(f"compressed state DB is corrupt: {exc}") from exc
            with open(staged, "rb") as fh:
                if fh.read(len(SQLITE_HEADER)) != SQLITE_HEADER:
                    raise StateSyncError(
                        "decompressed state is not a SQLite database — refusing to use it")
        elif head == SQLITE_HEADER:
            staged = plain
        else:
            raise StateSyncError(
                "decrypted state is neither a SQLite database nor a compressed one — "
                "refusing to use it")
        # Copy within the temp dir's lifetime, then replace in one step.
        partial = out_path.with_name(out_path.name + ".partial")
        try:
            shutil.copyfile(staged, partial)
            os.replace(partial, out_path)
        except OSError:
            partial.unlink(missing_ok=True)
            raise


# ── baseline bookkeeping ─────────────────────────────────────────────────────


def default_baseline_path() -> Path:
    """Outside the checkout, deliberately.

    A file under the working tree would be either a modified tracked file or an
    untracked one, and a dirty tree is what broke state persistence for sixteen
    hours on 2026-08-11. RUNNER_TEMP is per-job on GitHub-hosted runners.
    """
    base = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
    return Path(base) / BASELINE_FILENAME


def read_baseline(path: Path) -> Optional[str]:
    """The blob SHA this run's DB was pulled from.

    None means "unknown" — no pull recorded one, e.g. the pull step failed and
    the `if: always()` push still ran. Unknown is treated as a conflict, so the
    branch is merged in rather than overwritten by a file that may never have
    contained it.
    """
    try:
        recorded = path.read_text().strip()
    except OSError:
        return None
    return recorded or None


def write_baseline(path: Path, blob_sha: Optional[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{blob_sha or ''}\n")


# ── pull ─────────────────────────────────────────────────────────────────────


def pull(repo: Path, db_path: Path, baseline_path: Path) -> int:
    commit = fetch_state(repo)
    if commit is None and remote_state_exists(repo) is not False:
        # "Start fresh" is only ever correct when there is demonstrably nothing
        # there. A run that starts from an empty DB while the branch holds a full
        # one believes no lead has ever been emailed, and the cadence gates that
        # protect every lead read from these tables.
        raise StateSyncError(
            f"'{STATE_BRANCH}' could not be fetched and cannot be shown not to exist — "
            f"refusing to run against an empty state DB")

    blob = state_blob_sha(repo, commit)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    if blob is None:
        log(f"No encrypted state DB on '{STATE_BRANCH}' — starting fresh")
        write_baseline(baseline_path, None)
        return 0

    with tempfile.TemporaryDirectory() as tmp:
        enc = Path(tmp) / "state.enc"
        _, payload = git(repo, "cat-file", "blob", blob, binary=True)
        enc.write_bytes(payload)
        decrypt(enc, db_path)

    # Recorded only after a successful decrypt: a baseline for a DB we do not
    # actually hold would let a later push claim it had seen that state.
    write_baseline(baseline_path, blob)
    log(f"Pulled and decrypted {db_path} from {blob[:12]} "
        f"({db_path.stat().st_size} bytes)")
    # Said here, at the start of the run, rather than first discovered by the
    # push. Never fatal: the run's own reads work or fail on their own terms.
    result = _quick_check_or_error(db_path)
    if result != "ok":
        log(f"::warning::The state DB pulled from {blob[:12]} fails SQLite's integrity "
            f"check ({result}). The damage is on '{STATE_BRANCH}', not from this run; "
            f"the DB needs a repair.")
    return 0


# ── push ─────────────────────────────────────────────────────────────────────


def _quick_check(db_path: Path) -> str:
    """Return "ok", or SQLite's own account of what is wrong, on one line.

    Raises sqlite3.DatabaseError when the file cannot be read as a DB at all.
    """
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
    finally:
        conn.close()
    result = row[0] if row else "no result"
    return result if result == "ok" else " ".join(str(result).split())[:300]


def _quick_check_or_error(db_path: Path) -> str:
    try:
        return _quick_check(db_path)
    except sqlite3.DatabaseError as exc:
        return f"unreadable: {exc}"


def settle_db(db_path: Path) -> Optional[str]:
    """Make the file on disk a complete, consistent DB before it is packed.

    The push runs under `if: always()`, so it also runs after the job timeout
    killed the automation, possibly mid-write. The DB uses SQLite's default
    rollback journal: a killed transaction leaves a hot `-journal` file and a
    main file that may hold half-written pages, and packing only the main file
    would push exactly that. Opening the DB and reading it makes SQLite roll the
    hot journal back; quick_check then confirms the result.

    An unreadable DB is refused here. One that opens but fails quick_check is
    returned as what quick_check found (None means sound), and push() decides
    against the branch: see _refuse_unless_the_branch_is_already_damaged.
    """
    try:
        result = _quick_check(db_path)
    except sqlite3.DatabaseError as exc:
        raise StateSyncError(f"state DB at {db_path} is unreadable — refusing to push it: {exc}") from exc
    return None if result == "ok" else result


def _refuse_unless_the_branch_is_already_damaged(repo: Path, db_path: Path, damage: str) -> None:
    """Refuse a DB that fails quick_check, unless the branch's DB fails it too.

    Every job pulls the same DB, so damage already on the branch is in every
    run's copy. Refusing those pushes would protect nothing — the branch keeps
    its damaged DB either way — and would lose every run's rows, the same
    "rows never persist" failure that froze the cadence clocks in Oct-Nov 2026.
    So: never make the branch worse. A sound tip, an empty branch, or a tip
    that cannot be fetched means this run's DB may be the worse one, and it is
    refused.
    """
    tip = fetch_state(repo)
    blob = state_blob_sha(repo, tip)
    tip_result = None
    if blob is not None:
        with tempfile.TemporaryDirectory() as tmp:
            enc = Path(tmp) / "tip.enc"
            theirs = Path(tmp) / "tip.sqlite3"
            _, payload = git(repo, "cat-file", "blob", blob, binary=True)
            enc.write_bytes(payload)
            decrypt(enc, theirs)
            tip_result = _quick_check_or_error(theirs)
    if tip_result is None or tip_result == "ok":
        raise StateSyncError(
            f"state DB at {db_path} failed its integrity check ({damage}) — refusing to push it")
    log(f"::warning::The state DB fails its integrity check ({damage}), and so does the DB "
        f"already on '{STATE_BRANCH}' ({blob[:12]}: {tip_result}). The damage predates this "
        f"run, so pushing anyway rather than losing its rows. The state DB needs a repair.")


def _commit_blob(repo: Path, enc_path: Path, parent: Optional[str], message: str) -> str:
    """Build a commit holding exactly one file, without touching HEAD.

    The temporary index starts EMPTY (never read-tree of the parent), so the
    tree is the encrypted blob and nothing else — which is what keeps the state
    branch free of the repository it lives in.
    """
    _, blob = git(repo, "hash-object", "-w", "--", str(enc_path))
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{BLOB_PATH}", index=index)
        _, tree = git(repo, "write-tree", index=index)
    args = ["commit-tree", tree, "-m", message]
    if parent:
        args += ["-p", parent]
    _, commit = git(repo, *args)
    return commit


def push(
    repo: Path,
    db_path: Path,
    baseline_path: Path,
    attempts: int = PUSH_ATTEMPTS,
) -> int:
    if not db_path.exists():
        log(f"No state DB at {db_path} — nothing to push")
        return 0

    damage = settle_db(db_path)
    if damage is not None:
        _refuse_unless_the_branch_is_already_damaged(repo, db_path, damage)
    baseline = read_baseline(baseline_path)
    if baseline is None:
        log("No pull baseline recorded for this run — treating the branch as "
            "moved and merging it in before pushing")

    for attempt in range(1, attempts + 1):
        parent = fetch_state(repo)
        if parent is None and remote_state_exists(repo) is not False:
            # The branch is (or may be) there and we could not read it. A commit
            # built without it as its parent can only be pushed by forcing, and
            # forcing is the bug. Try again; run out of attempts and fail loudly.
            log(f"Could not fetch '{STATE_BRANCH}' (attempt {attempt}) — refusing to build a "
                f"commit that does not descend from it")
            continue
        current = state_blob_sha(repo, parent)

        if current != baseline:
            if current is None:
                # The branch is gone (or has no DB yet). There is nothing to
                # merge and nothing to lose by creating it.
                log(f"'{STATE_BRANCH}' holds no state DB — this push creates it")
            else:
                log(f"CONFLICT: '{STATE_BRANCH}' moved to {current[:12]} since this run "
                    f"pulled {(baseline or 'nothing')[:12]} — merging it in rather than "
                    f"overwriting it")
                _merge_branch_into(repo, current, db_path)
            baseline = current

        with tempfile.TemporaryDirectory() as tmp:
            enc = Path(tmp) / "state.enc"
            encrypt(db_path, enc)
            size = enc.stat().st_size
            if size > MAX_BLOB_BYTES:
                log(f"::error::Encrypted state DB is {size} bytes (DB {db_path.stat().st_size} "
                    f"bytes, compressed) — over the {MAX_BLOB_BYTES}-byte safety limit; GitHub "
                    f"refuses files over {GITHUB_FILE_LIMIT_BYTES} bytes. Not pushing. This "
                    f"run's rows were NOT persisted. Nothing was overwritten.")
                return 1
            if size > WARN_BLOB_BYTES:
                log(f"::warning::Encrypted state DB is {size} bytes, past the {WARN_BLOB_BYTES}-byte "
                    f"early-warning line; pushes stop at {MAX_BLOB_BYTES}. Pushing. The DB needs "
                    f"pruning or a VACUUM before it gets there.")
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            # A ROOT commit, never a child of the tip (2026-12-10). Each push
            # adds a ~28 MB encrypted blob git cannot delta; chained, 4,101 of
            # them reached GitHub's 100 GB repository quota and every push to
            # the repository was refused. With no parent the branch is always
            # exactly one commit, and the blob it replaces becomes unreachable
            # for GitHub to collect.
            commit = _commit_blob(
                repo, enc, None, f"state: update encrypted SQLite DB [{stamp}]")
            log(f"Encrypted state DB ({size} bytes, compressed from "
                f"{db_path.stat().st_size} bytes) → {commit[:12]}")

        # The compare-and-swap is now the lease instead of the fast-forward
        # check: the push lands only if the branch is still at the tip this
        # attempt fetched (or still absent). A sibling's push in between moves
        # the tip, the lease fails, and we go round again and merge — exactly
        # the old guarantee. It is never an unconditional force.
        lease = f"--force-with-lease=refs/heads/{STATE_BRANCH}:{parent or ''}"
        rc, output = git(
            repo, "push", lease, "origin", f"{commit}:refs/heads/{STATE_BRANCH}", check=False)
        if rc == 0:
            write_baseline(baseline_path, state_blob_sha(repo, commit))
            log(f"Pushed to '{STATE_BRANCH}' (attempt {attempt}): {commit[:12]}")
            return 0
        if _is_permanent_refusal(output):
            log(f"Push refused by the remote (attempt {attempt}) — not a lost race, so "
                f"retrying cannot help: {_why(output)}")
            break
        log(f"Push rejected (attempt {attempt}) — the branch moved again: {_why(output)}")

    # Deliberately not an unconditional force push. The run's writes are still in its local
    # file and are lost either way, but a loud failure is what tells anyone that
    # they are — the silence is what made 2026-08-11 permanent.
    log(f"::error::State DB push failed (up to {attempts} attempts). This run's rows "
        f"were NOT persisted. Nothing was overwritten.")
    return 1


def _merge_branch_into(repo: Path, blob: str, db_path: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        enc = Path(tmp) / "theirs.enc"
        theirs = Path(tmp) / "theirs.sqlite3"
        _, payload = git(repo, "cat-file", "blob", blob, binary=True)
        enc.write_bytes(payload)
        decrypt(enc, theirs)
        try:
            summary = merge_databases(str(db_path), str(theirs))
        except MergeError as exc:
            raise StateSyncError(str(exc)) from exc
    log(f"Merged: {format_summary(summary)}")


# ── CLI ──────────────────────────────────────────────────────────────────────


def main(argv: Optional[Sequence[str]] = None) -> int:
    """`python -m fub_automation.state_sync pull|push` — used by
    .github/actions/state-sync.

    Exit codes are the contract with that action:
      0 — pulled, or pushed (including "nothing to push").
      1 — the state DB could not be pulled or could not be persisted. Loud on
          purpose: a run whose writes did not land must not look like a run
          that succeeded.
    """
    parser = argparse.ArgumentParser(
        description="Sync the encrypted SQLite state DB with the 'state' branch.")
    parser.add_argument("mode", choices=["pull", "push"])
    parser.add_argument("--repo", default=".", help="Repository root (default: cwd).")
    parser.add_argument("--db", default=DB_PATH, help="Decrypted DB path, relative to --repo.")
    parser.add_argument(
        "--baseline", default=None,
        help="File holding the blob SHA this run pulled. Defaults to "
             f"$RUNNER_TEMP/{BASELINE_FILENAME}, outside the checkout.")
    parser.add_argument("--attempts", type=int, default=PUSH_ATTEMPTS)
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    db_path = Path(args.db)
    if not db_path.is_absolute():
        db_path = repo / db_path
    baseline_path = Path(args.baseline) if args.baseline else default_baseline_path()

    try:
        if args.mode == "pull":
            return pull(repo, db_path, baseline_path)
        return push(repo, db_path, baseline_path, attempts=args.attempts)
    except StateSyncError as exc:
        log(f"::error::{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
