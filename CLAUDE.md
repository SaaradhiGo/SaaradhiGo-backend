## Session rules (owner, 25 Dec 2026)
- No background agents unless Srini asks. Do the work yourself.
- No CI watchers or polling loops. Check CI once when you need it (`gh run view <id> --log-failed`). If logs are unavailable, run only the failing test groups locally.
- Never run the full test suite locally except before a release.
- Never print server responses that can contain personal data; print status codes and IDs only.
- Every step ends when it finishes, never on a timer. If blocked more than 10 minutes, stop and report.

## Working rules (cost-aware)
- Run only the tests for files you changed; let CI run the full suite. Run the full suite locally only before a release.
- No synthetic large-scale datasets, load tests or agent "new-hire" simulations unless the owner asks.
- One PR per feature. Bundle small fixes into it.
- Comments and docstrings: 3 lines max, explaining why, not history. AUDIT.md entries: 10 lines max.
- Commit messages: a subject plus up to 5 lines.
- Reports to the owner: 15 lines max. What shipped (PR + commit), what needs the owner, what's next.
- Ask before starting anything estimated at more than 2 hours of work.

## Worktrees
- Worktrees go under one folder outside the repos, `~/sg-worktrees/`, at most two at a time.
- When a PR merges, remove its worktree and local branch in the same session.
- At the end of every run, `git worktree list` shows only the main checkout plus any worktree with an open PR, and every main checkout is on its default branch and clean.
- At the end of every agent session, run `scripts/worktree-status.sh` from `saaradhigo-internal-docs` and fix anything it flags.

## Firebase (push), owner round 20, 1 Jan 2027
- ONE Firebase project for everything: `saaradhigo-app` (Google account deeptrics@gmail.com). It holds the rider and driver apps for Android (`com.saaradhigo.rider`, `com.saaradhigo.driver`) and iOS (same bundle ids).
- The backend's push key (GitHub secret `FIREBASE_CREDENTIALS_JSON` → SSM `<prefix>/backend/FIREBASE_CREDENTIALS_JSON`) must be a `saaradhigo-app` service account; `infra/scripts/secrets-to-ssm.sh` prints its project and warns otherwise.
- `saaradhigo-4f8ad` is an old project (only in stale app `main` checkouts); never use it.
