# AGENTS.md

Read `README.md` and `tests/README.md` first. This file only adds what they don't say.

## Don't break the paper repos

[access-om3-paper-1](https://github.com/ACCESS-Community-Hub/access-om3-paper-1), [access-cm3-paper-1](https://github.com/ACCESS-Community-Hub/access-cm3-paper-1) and [access-om3-live](https://github.com/chrisb13/access-om3-live) (the nightly OM3 monitor, which uses OM3's pinned copy) depend on this package; a change must work for all three. They rely on:

- `mkfigs.sh` as `parse_mkfigs_sh` reads it, which must match what bash builds
- the template notebook's `parameters` cell and the `MkmdWriter` calls (`savefig`, `table`)
- `mkfigs_issues.py` (`ISSUES`, `CATEGORIES`), and `CITATION.cff` entries starting `- given-names:`
- the docs files `pushit` writes, keeping text between `<!-- preamble-extra -->` markers
- the CLI commands, their flags and printed output (access-om3-live calls `mkfigs.run` directly)
- the layout of `mkfigs_output_<ENAME>/mkmd/` and the line formats in `mkfigs_run.log` and `mkfigs_errors.log` (`FAILED: <notebook>` sections), which access-om3-live's `scripts/build_site.py` reads

If a PR changes any of these, say so at the top of the description and add a line to `HISTORY.rst`.

access-om3-paper-1's [Notebook checks](https://github.com/ACCESS-Community-Hub/access-om3-paper-1/actions/workflows/notebook-checks.yml) (`notebooks/check_notebooks.py`) repeats some of these rules: the required `parameters` names, the `MkmdWriter(` cell and its own reading of the `mkfigs.sh` array. If a change affects any of them, say in the PR that `check_notebooks.py` needs updating to match.

## Never weaken

- Nothing publishes a Figshare article; the fake server in `tests/conftest.py` has no publish endpoint on purpose.
- `--dry-run` writes nothing, locally or on Figshare.
- Renders go on `eval-<ENAME>` branches, never `main`; mkfigs prints `git` commands but doesn't push.
- Don't submit PBS jobs (including direct `qsub` commands), run `pushit` without `--dry-run`, or run live Figshare tests unless explicitly asked.

## Tests

- New behaviour gets a test that fails on `master`; say you checked.
- Don't edit an existing test to make it pass. If its expectation is wrong, change it in its own commit and explain why.
- Prefer running real code on a fake paper-repo tree over mocking internal functions.

## Pull requests

- Don't commit, push, open or close issues or PRs, or post comments or reviews on GitHub unless explicitly asked.
- Use an existing issue or ask the user before opening one. Work on a short-lived branch named `<issue number>-<short-name-with-hyphens>` ([ACCESS-NRI branch conventions](https://github.com/ACCESS-NRI/dev-docs/wiki/Git-and-Github#branches)). Put `Closes #<issue>` in the PR description. If the branch is abandoned, ask before closing the issue.
- Keep PRs small, focused and independently reviewable. One logical change per PR. If a task involves multiple changes, split it into smaller PRs, each with its own tests. Prefer a series of small PRs over one large PR. No unrelated refactors or reformatting.
- If a large PR is unavoidable, explain why and agree on the scope with the user before proceeding.
- In the description, say what was run: CI only, or on Gadi (command, `ENAME`, paper repo commit). Say how AI tools were used.

## Releases

Once a new release is on [PyPI](https://pypi.org/project/access-model-mkfigs/), ask the user, then open an ACCESS-Analysis-Conda issue with the [package request template](https://github.com/ACCESS-NRI/ACCESS-Analysis-Conda/issues/new?template=package-request.yml), asking for `access-model-mkfigs` in `conda/analysis3` to be bumped to the new version (put it under "Preferred Version").
