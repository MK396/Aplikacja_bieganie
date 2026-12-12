# CLAUDE.md

`.context/CONTEXT.md` is the single source of truth for this repository's context. It is imported
below, so it is loaded in every session:

@.context/CONTEXT.md

## Rules

1. **Start of session:** rely on `.context/CONTEXT.md` for context. If it is not loaded, read it first.
   A `SessionStart` hook runs `.context/check.sh`; if it reports
   commits, check them against the file and fix any drift.
2. **Every commit:** before committing, compare the staged diff with `.context/CONTEXT.md` and update
   it so it describes the tree as it will be after the commit. Stage it in the **same commit**.
   If nothing in it is affected (e.g. a typo fix), leave it unchanged.
3. **Merges, rebases, pulls:** after bringing in others' commits, bring the file up to date with them.
4. **Content:** describe the current state, not a changelog (git already holds history). Remove
   outdated statements. Keep it concise, and mark anything unverified as such.
5. **Conflicts:** if the file disagrees with the code, the code is right; correct the file.
6. **One place:** do not duplicate project context here or in other context files.
