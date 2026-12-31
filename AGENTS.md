---
description: Enforce strict Big-one project scope in this workspace
---

# Workspace Scope Policy — Big-one Only

This workspace (`d:\Personal Projects\Big-one`) belongs **exclusively to the Big-one project**.

## Mandatory Rules

1. **Warn and refuse unrelated generation**: If a user request asks to build, scaffold, script, generate, or store any unrelated project, application, media workflow, or non-Big-one files inside this workspace, **stop and warn the user** before creating or modifying anything.
2. **Never write unrelated content here**: Do not create subdirectories, temporary test projects, extra virtual environments, assets, or code files in `d:\Personal Projects\Big-one` for anything outside Big-one.
3. **Advise a separate workspace**: Tell the user clearly that this workspace is reserved strictly for Big-one, and ask them to open or specify a separate project folder outside `d:\Personal Projects\Big-one` for any unrelated work.

