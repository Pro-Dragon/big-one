# Git Recovery and Workflow Cheat Sheet
Save unfinished edits temporarily with `git stash push -u` and restore later using `git stash pop`.
Use `git rebase -i HEAD~4` to squash noisy work-in-progress commits on a private feature branch. Bring a single bugfix commit onto another branch using `git cherry-pick <sha>`.
When a commit seems lost after a bad reset or accidental branch deletion, inspect `git reflog` to find the previous HEAD commit and recover it cleanly. Use `git bisect` for binary search over commit history to locate the exact regression.
