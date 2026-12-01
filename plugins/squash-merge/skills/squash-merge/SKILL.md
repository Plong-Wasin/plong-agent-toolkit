---
name: squash-merge
description: >
  Squash-merge a GitHub pull request with `gh` and delete its remote branch, but only
  when required checks pass and the merge state is clean. Use when the user says
  "squash merge", "merge this PR and delete the branch", "merge แล้วลบ branch",
  "squash merge pr", or asks to land a PR. Never bypasses failed checks, never uses
  admin override, never touches protected branches.
---

# Squash-merge a PR and delete its branch

Merging and deleting a remote branch are hard to undo. The user's request to merge a PR is
authorization for that PR only; it does not extend to other PRs or to later sessions.

## Step 1: Identify the PR

Use the PR number or URL the user gave. If none, use the current branch's PR
(`gh pr view`). If more than one PR could match, ask which one.

## Step 2: Check it is safe to merge

```bash
gh pr view <pr> --json number,title,state,isDraft,baseRefName,headRefName,headRepositoryOwner,mergeStateStatus,reviewDecision,statusCheckRollup
gh pr checks <pr>
```

Merge only when all of these hold:

- `state` is `OPEN` and `isDraft` is `false`.
- `mergeStateStatus` is `CLEAN`.
- Every required check has passed. A pending check means wait (`gh pr checks <pr> --watch`),
  not merge. A failed check means stop and report it.
- `reviewDecision` is not `CHANGES_REQUESTED`.

If the state is `BEHIND` or `DIRTY`, update the branch or resolve the conflicts when that is
feasible, push, and re-run this step. Never use `--admin`, never merge with `--auto` to dodge a
failing check, and never disable a branch rule.

Stop and ask when the head branch is `main`, `master`, `develop`, `staging`, or `release/*`,
or when the PR comes from a fork (`headRepositoryOwner` differs from the base repo owner).

## Step 3: Squash-merge and delete the branch

Check that the PR title reads as the commit subject you want in history (for a repo that uses
Conventional Commits, `<type>: <summary>`). Fix the title with `gh pr edit` first if not.

```bash
gh pr merge <pr> --squash --delete-branch
```

If `--delete-branch` fails locally because the branch is checked out in a worktree, the merge
may still have succeeded. Do not retry the merge; go to Step 4 and delete the remote branch
separately.

## Step 4: Verify

```bash
gh pr view <pr> --json state,mergedAt,mergeCommit
git ls-remote --exit-code --heads origin <headRefName>
```

- `state` must be `MERGED`.
- `ls-remote` must exit with 2 (branch gone). If the branch still exists, delete it:
  `git push origin --delete <headRefName>`.
- Remove the local branch only when it is not checked out and the user has no unpushed work
  on it: `git branch -d <headRefName>` (lowercase `-d`; it refuses unmerged work, which is
  intended, and a squash merge may need the user's go-ahead for `-D`).

## Step 5: Report

Give the PR link, the squash commit SHA on the base branch, and whether the remote and local
branches are gone. If a step was skipped or failed, say which and why.
