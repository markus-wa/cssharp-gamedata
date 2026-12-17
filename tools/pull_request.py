"""Opens a pull request on this data repo from the changes in a checkout. Shared by the scripts that propose Gamedata."""

import subprocess


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def require_clean(root):
    """Refuses a checkout with uncommitted changes, which propose() would sweep into the pull request."""
    if git(root, "status", "--porcelain"):
        raise SystemExit(f"{root}: uncommitted changes; commit or stash them first")


def propose(root, branch, title, body, labels=()):
    """Commits every change in ROOT to a new BRANCH off HEAD (message = title + body, the pull request's payload),
    switches back, and opens the pull request with LABELS. Without a git remote it stops after the commit and prints
    so."""
    git(root, "switch", "-q", "-c", branch)
    git(root, "add", "-A")
    # unsigned: runs unattended (CI per build's timer), where a signing key prompts for its PIN; a human reviews the PR
    git(root, "-c", "commit.gpgsign=false", "commit", "-q", "--cleanup=verbatim", "-m", f"{title}\n\n{body}")  # the payload, byte for byte
    git(root, "checkout", "-q", "-")  # not `switch -`: HEAD may have been detached
    if not git(root, "remote").strip():
        print(f"{branch}: committed; no git remote, skipped gh pr create")
        return
    git(root, "push", "-q", "-u", "origin", branch)
    subprocess.run(["gh", "pr", "create", "--head", branch, "--title", title, "--body", body,
                    *(arg for label in labels for arg in ("--label", label))], cwd=root, check=True)
