# access-model-mkfigs

[![CI](https://github.com/ACCESS-NRI/access-model-mkfigs/actions/workflows/ci.yml/badge.svg)](https://github.com/ACCESS-NRI/access-model-mkfigs/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/ACCESS-NRI/access-model-mkfigs/branch/master/graph/badge.svg)](https://codecov.io/gh/ACCESS-NRI/access-model-mkfigs)

Evaluation figure workflow for ACCESS model paper repositories.

* License: Apache-2.0

## Overview

`access-model-mkfigs` runs a paper repo's analysis notebooks against one experiment on NCI's Gadi,
uploads the figures and rendered notebooks to Figshare, and adds the results to the paper repo's
MkDocs site. It is used by:

* [`access-om3-paper-1`](https://github.com/ACCESS-Community-Hub/access-om3-paper-1)
* [`access-cm3-paper-1`](https://github.com/ACCESS-Community-Hub/access-cm3-paper-1)

The two repos are laid out slightly differently:

| | access-om3-paper-1 | access-cm3-paper-1 |
|---|---|---|
| `mkfigs.sh` and notebooks | `notebooks/` | `notebooks/polished-python/` |
| Extra settings in `mkfigs.sh` | none (OM3 is the default) | `MKFIGS_MODEL_NAME`, `MKFIGS_REPO_URL`, `--notebooks-subdir polished-python` (see [Other models](#other-models)) |

Below, **"the `mkfigs.sh` directory"** means `notebooks/` for OM3 and `notebooks/polished-python/` for CM3.

There are three steps:

| Step | Command | Where it runs | What it does |
|---|---|---|---|
| 1. Run | `qsub mkfigs.sh` | PBS job | Runs every notebook listed in `mkfigs.sh` with papermill and saves the results to `mkfigs_output_<ENAME>/` next to `mkfigs.sh` |
| 2. Upload | `python3 -m mkfigs.pushit` | Login node (needs internet) | Uploads results to Figshare and adds pages to the docs site |
| 3. Check | `python3 -m mkfigs.pushit --check-figshare-upload` | Login node | After you publish on Figshare: checks the links work and prints the `git` commands to commit and tag |

## How paper repos get the package

Paper repos do **not** `pip install` this package. It is included as a git submodule at
`external/access-model-mkfigs`, pinned to a commit, and put on the Python path:

* `mkfigs.sh` sets `PYTHONPATH` before running notebooks.
* Notebooks run `import mkfigs_bootstrap`, which does the same for interactive sessions.
* For login-node commands, you set `PYTHONPATH` yourself (below).

This keeps batch runs, interactive notebooks and follow-up commands on the same version. It is a
stop-gap until the package is available in the `conda/analysis3` environment.

## One-off setup

```bash
# 1. Figshare personal token (Figshare >  user icon in the upper right > Integrations > Personal tokens > Create personal token)
echo "<your-token>" > ~/.figshare_token && chmod 600 ~/.figshare_token
#    (or export FIGSHARE_TOKEN=<your-token>)

# 2. Clone the paper repo WITH its submodule (OM3 shown; CM3 is the same)
cd /g/data/$PROJECT/$USER
git clone --recurse-submodules git@github.com:ACCESS-Community-Hub/access-om3-paper-1.git
# git clone --recurse-submodules git@github.com:ACCESS-Community-Hub/access-cm3-paper-1.git
#    already cloned without it? from inside the clone:
#    git submodule update --init --recursive
```

## Login-node environment

All `python3 -m mkfigs.*` commands must be run **from the `mkfigs.sh` directory**
(they read `ENAME`, `ESMDIR` and the notebook list from `mkfigs.sh`):

```bash
module purge
module use /g/data/xp65/public/modules
module load conda/analysis3        # use the same module as in mkfigs.sh (the CM3 paper repo pins conda/analysis3-26.08)
cd /g/data/$PROJECT/$USER/access-om3-paper-1/notebooks
# cd /g/data/$PROJECT/$USER/access-cm3-paper-1/notebooks/polished-python
export PYTHONPATH="$(git rev-parse --show-toplevel)/external/access-model-mkfigs/src:${PYTHONPATH}"
```

## Workflow: first run for an experiment

1. In `mkfigs.sh`, set `ENAME` and `ESMDIR` and edit the notebook `array`.
   If several `ENAME=`/`ESMDIR=` lines are uncommented, **the last one wins** (for both bash and
   `pushit`), so comment out the others to avoid surprises.
2. Make sure the experiment's storage project is in the `#PBS -l storage=` line.
3. Optional (OM3): `python3 check_mkfigs_issues.py` checks every notebook in the array exists and has
   a GitHub issue in `mkfigs_issues.py`.
4. Check, run, and look at what happened:

   ```bash
   git submodule status        # must start with a space; a leading "-" means: git submodule update --init
   cd notebooks                # the directory that contains mkfigs.sh (CM3: notebooks/polished-python)
   qsub mkfigs.sh              # submit from this directory: mkfigs.sh finds the repo root from here
   ```

   Or, to finish sooner, run each notebook as its own PBS job (same `#PBS` settings from `mkfigs.sh`,
   about the same SU cost; the run takes as long as the slowest notebook instead of all of them added up):

   ```bash
   python3 -m mkfigs.submit --dry-run   # print the qsub commands
   python3 -m mkfigs.submit             # every notebook in the array (or name some: ... submit SST MLD)
   ```

   This needs the login-node environment below and a `mkfigs.sh` that keeps a notebook list passed in
   with `qsub -v`, i.e. `MKFIGS_NOTEBOOKS="${MKFIGS_NOTEBOOKS:-...}"`. A small summary job runs after the
   others and writes the usual summary and `mkfigs_errors.log`; read `mk_summary.o*` instead of `mkfigs.sh.o*`.

   Submit again for the same experiment from this directory once the summary finishes. The notebooks
   and summary share `mkfigs_output_<ENAME>/`, so keep direct `qsub mkfigs.sh` runs separate as well.
   The summary removes the lock automatically. If an interrupted submission or a cancelled
   summary leaves the lock behind, confirm that all jobs from that submission have stopped,
   then remove the empty directory with `rmdir mkfigs_output_<ENAME>/.mkfigs-submit.lock` and retry.

   **The job exits 0 even if some notebooks failed**, so read the results. The log files are in
   `mkfigs_output_<ENAME>/mkmd/` (not next to the notebooks):

   ```bash
   grep -hE "Succeeded|FAILED" mkfigs.sh.o*     # which notebooks passed and which failed
   grep -A2 '^FAILED:' mkfigs_output_*/mkmd/mkfigs_errors.log | grep -v '^===\|^--'   # the error for each
   ```

   Every notebook gets a `*_rendered.ipynb` in `mkfigs_output_<ENAME>/`, **including failed ones**, so
   its presence does not mean it worked. (`mkfigs.sh.e*` is mostly a `set -x` trace plus Dask shutdown
   noise; `mkfigs_errors.log` and the `.o` summary are what to read.)

5. Upload (in the login-node environment above):

   ```bash
   python3 -m mkfigs.pushit --dry-run                    # optional preview, changes nothing
   python3 -m mkfigs.pushit
   python3 -m mkfigs.pushit --check-figshare-integrity   # optional, before publishing
   ```

   The `--dry-run` table lists each notebook in the `array`:

   | Status | Meaning |
   |---|---|
   | `OK (n PNGs)` | ran and produced figures; will be uploaded |
   | `FAILED (no PNGs or markdown)` | errored (see `mkfigs_errors.log`) **or** ran but saved no figures |
   | `NOT RUN` | in the `array` but no output from this run |
   | `PREV COMMITTED` | not in this run; kept from the last published version |

6. Log in to Figshare and publish the article. Or run `python3 -m mkfigs.pushit --publish`, which
   runs `--check-figshare-integrity`, publishes the article only if that passes, waits for the
   links to go public and then does step 7's check. Publishing cannot be undone.
7. `python3 -m mkfigs.pushit --check-figshare-upload`, then run the `git` commands it prints. These
   commit the docs pages on a branch named `eval-<ENAME>` (not `main`), create a tag named
   `<ENAME>-YYYY.MM.NNN` on that commit, push both, and switch back to `main`.

   The commit stays off `main` because it includes the notebooks as papermill ran them (with the
   injected `# Parameters` cell), which breaks interactive use and causes merge conflicts for anyone
   editing a notebook ([#8](https://github.com/ACCESS-NRI/access-model-mkfigs/issues/8)). The
   ReadTheDocs version is built from the tag, so it does not matter which branch the tag is on.

## Workflow: add or re-run notebooks for an existing experiment

Start from the paper repository root,

```bash
git fetch --tags
```

### 1. Select the evaluation branch

if `eval-<ENAME>` already exists, then switch to it:
```
git checkout eval-<ENAME>
```

There may be only a historical tag and no evaluation branch. In this case, create the branch using the latest published tag,

```bash
git switch -c eval-<ENAME> refs/tags/<ENAME>-YYYY.MM.NNN  # tag printed by the last --check-figshare-upload
```

### 2. Update the access-model-mkfigs submodule if necessary

```bash
git submodule update --init --recursive    # in case the pinned commit changed
```

Historical tags may pin an older access-model-mkfigs commit that predates the branch-based publishing workflow. If so, update the submodule to a reviewed revision containing the new workflow. For example,

```bash
git -C external/access-model-mkfigs fetch https://github.com/ACCESS-NRI/access-model-mkfigs.git master
git -C external/access-model-mkfigs checkout --detach FETCH_HEAD
```

If the submodule was updated, include `external/access-model-mkfigs` in the next render commit so the publication tag records the version used.

### 3. Restore previously published results

From the directory containing `mkfigs.sh`:

```bash
cd notebooks
# For CM3: cd notebooks/polished-python
python3 -m mkfigs.restore                  # downloads the previously published notebooks
```

This downloads the previously published notebooks and restores their markdown summaries. New or re-run notebooks take priority over restored results.

Then edit the notebook `array` in `mkfigs.sh` (add new notebooks, or keep only the ones to re-run)
and continue from step 4 above. `pushit` merges new results with the restored ones; new results
take priority.

### 4. Commit and publish the new evaluation

At step 7, `--check-figshare-upload` sees the earlier tag and the existing `eval-<ENAME>`
branch, so it prints `git switch eval-<ENAME>` and the next tag (e.g. `…2026.07.000` → `…2026.07.001`;
the serial restarts at `000` in a new month). It warns if notebooks from the earlier tag are
missing from this render, which usually means `mkfigs.restore` was skipped.

## Running from GitHub Actions

`.github/workflows/mkfigs.yml` is a reusable workflow that runs the workflows above from a paper repo's
**Actions** tab, doing the Gadi steps over SSH. **How to use it** (the form, and step-by-step recipes) is in
each paper repo's README, under "For maintainers: running the notebooks and publishing with GitHub Actions"
([access-om3-paper-1](https://github.com/ACCESS-Community-Hub/access-om3-paper-1#for-maintainers-running-the-notebooks-and-publishing-with-github-actions),
[access-cm3-paper-1](https://github.com/ACCESS-Community-Hub/access-cm3-paper-1#for-maintainers-running-the-notebooks-and-publishing-with-github-actions)).
Its Gadi plumbing comes from [access-om3-live](https://github.com/chrisb13/access-om3-live): the SSH set-up
(`ci/gadi/ssh_setup.sh`, which access-om3-live took from ACCESS-NRI/COSIMA-recipes-workflow), the secret
names, the `qstat` wait and the `rsync` of results.

| Mode | Run from | What runs | Publishes? |
|---|---|---|---|
| `new experiment` | default branch only | The `mkfigs.sh` array, or the listed notebooks | Yes, after a second approval |
| `update a published experiment` | default branch only | Only the listed notebooks, on top of `eval-<ENAME>`; earlier results restored | Yes, as a new Figshare version |
| `preview a branch` | any branch of the repo | The listed notebooks, on one or more experiments | Never |

Jobs: `plan` checks the inputs; `run` (environment `mkfigs`, no Figshare token, once per experiment) runs the
notebooks on Gadi and builds a preview on the runner (`mkfigs-preview`, `mkfigs-gallery`), attached to the run
for 10 days; `publish` (environment `mkfigs-publish`) uploads to Figshare, runs `mkfigs.pushit --publish`,
commits and tags on Gadi, and pushes `eval-<ENAME>` and the tag from the runner. Only manual dispatches on branches of the calling
repository are accepted; the modes refuse the wrong kind of experiment, and an update's publish refuses if
`eval-<ENAME>` moved meanwhile.

### One-off set-up in a paper repo

1. Bump `external/access-model-mkfigs` to a version with `mkfigs.set_experiment`, `mkfigs.gallery`
   and `pushit --publish` (or, until then, run with `mkfigs_version: latest release`).
2. Add a caller workflow, e.g. `.github/workflows/mkfigs.yml`:

   ```yaml
   name: mkfigs
   on:
     workflow_dispatch:
       inputs:
         mode: {description: "What to do", type: choice, options: [new experiment, update a published experiment, preview a branch], default: new experiment}
         ename: {description: "Experiment name (preview: one or more)", required: true}
         esm_file: {description: "Datastore .json on Gadi (update: blank = as published)", required: false, default: ""}
         notebooks: {description: "Notebooks to run (needed for update and preview)", required: false, default: ""}
         parameters: {description: "Extra papermill parameters (e.g. NYEARS=5)", type: string, default: ""}
         pick_up_jobs: {description: "Resume the specified run", type: boolean, default: false}
         resume_run: {description: "Original run ID-attempt, e.g. 123456-1", type: string, default: ""}
         mkfigs_version: {description: "access-model-mkfigs to run", type: choice, options: [pinned, latest release, master], default: pinned}
   concurrency:   # one new/update run per experiment at a time (previews are queued per experiment inside)
     group: mkfigs-${{ inputs.mode == 'preview a branch' && github.run_id || inputs.ename }}
   jobs:
     mkfigs:
       uses: ACCESS-NRI/access-model-mkfigs/.github/workflows/mkfigs.yml@<tag>
       permissions:
         contents: write                 # the publish job pushes eval-<ENAME> and its tag
       with:
         mode: ${{ inputs.mode }}
         ename: ${{ inputs.ename }}
         esm_file: ${{ inputs.esm_file }}
         notebooks: ${{ inputs.notebooks }}
         parameters: ${{ inputs.parameters }}
         resume_run: ${{ inputs.resume_run }}
         pick_up_jobs: ${{ inputs.pick_up_jobs }}
         mkfigs_version: ${{ inputs.mkfigs_version }}
         notebooks-dir: notebooks        # notebooks/polished-python for access-cm3-paper-1
   ```

3. A repo admin creates two environments under **Settings → Environments**:

   | | `mkfigs` | `mkfigs-publish` |
   |---|---|---|
   | Required reviewers | who may start runs | 2–3 people |
   | Prevent self-review | off | **on** |
   | Allow administrators to bypass | either | **off** |
   | Secrets | `GADI_USER`, `GADI_KEY` (and `GADI_KEY_PASSPHRASE` if it has one), `GADI_WORK_DIR` | the same, plus `FIGSHARE_TOKEN` |
   | Variables | `GADI_PROJECT` (NCI project the jobs are charged to), `GADI_KNOWN_HOSTS` | `GADI_KNOWN_HOSTS` |

   Set `GADI_KNOWN_HOSTS` to complete known_hosts lines for gadi.nci.org.au verified with NCI.
   Restrict the publish environment to the default branch. GitHub requires one approval from the
   listed reviewers. Approve previews only for code trusted to run under the Gadi account.
   The launcher should use literal `module purge`, `module use PATH` and `module load NAME`
   commands on separate lines. Each use/load line takes one argument.

   Keep these secrets **only** in the environments, not as repository secrets: a repository secret
   can be read by a workflow on any branch, without approval. Use an SSH key made just for this
   workflow, so it can be revoked on its own; the Figshare articles belong to whoever owns
   `FIGSHARE_TOKEN`. If the repo has rules protecting branches or tags, they must let GitHub
   Actions push `eval-*` branches and their tags.

Each run uses `$GADI_WORK_DIR/<owner>/<repo>/<mode>/<ENAME>/<run_id>-<attempt>/` on Gadi.
The checkout and its sibling `checkout.ci` belong to that attempt. After a timeout, select
`pick_up_jobs`, enter the logged key as `resume_run`, and repeat the original branch, settings
and workflow revision. Recovery reuses the original commit and jobs. Retain the directory until
publication or recovery finishes. Old runs can then be archived or removed by the maintainer.

If Git fails after publication, re-run the failed publish job. A saved `plan.json` lets it
finish the commit, tag or bundle without contacting Figshare again. If publication started
but no final plan exists, retries stop. Check the article and version with the owner first.
For a confirmed public version, use `mkfigs.pushit --check-figshare-upload` with the experiment
and `--git-plan` in the publication checkout recorded in `checkout.ci/publication-path`.
Verify the resulting plan before installing it as `checkout.ci/plan.json`. Only clear
`publish-started` after confirming that publication did not occur. Git pushes are atomic
across the branch and tag. Figshare and Git remain separate operations.

## Command reference

| Command | Purpose |
|---|---|
| `mkfigs.run --ename E --esmdir D --wfolder W [--notebooks-subdir DIR]` | Run the notebooks. Called by `mkfigs.sh`; you rarely run it directly. The notebook list comes from the `MKFIGS_NOTEBOOKS` variable that `mkfigs.sh` sets, and optional extra notebook parameters from `MKFIGS_PARAMETERS` (see below). |
| `mkfigs.pushit` | Upload results to Figshare and update the docs site. |
| `mkfigs.pushit --dry-run` | Show what would happen without changing anything. |
| `mkfigs.pushit --skip-figshare` | Update the docs site only, no upload. |
| `mkfigs.pushit --check-figshare-integrity [--fix-duplicates]` | Before publishing: check every upload is complete and not duplicated. `--fix-duplicates` removes duplicates that are safe to remove. |
| `mkfigs.pushit --check-figshare-upload` | After publishing: check the public links work and print the `git` commands. |
| `mkfigs.pushit --publish [--publish-wait-minutes N]` | Integrity check, then **publish** the Figshare article (cannot be undone; an already-public article is left alone), wait up to N minutes (default 10) for the links to go public, then `--check-figshare-upload`. |
| `--git-plan FILE` (with `--check-figshare-upload` or `--publish`) | Also write the branch, commit message, tag and files to `FILE` as JSON, for scripts. |
| `mkfigs.set_experiment --ename E --esmdir D [--notebooks NB ...] [--parameters NAME=VALUE ...]` | Point `mkfigs.sh` at one experiment: comments out the active `ENAME=`/`ESMDIR=` lines and adds the new pair, optionally replaces the notebook `array` and sets extra papermill parameters (`MKFIGS_PARAMETERS`), and adds the datastore's project to `#PBS -l storage=`. Used by the CI workflow. |
| `mkfigs.restore [--force]` | Download previously published notebooks so you can add to an experiment. `--force` downloads again even if present. |
| `--ename E` (`pushit`, `restore`) | Use a different experiment name from the one in `mkfigs.sh`. |

`pushit` reads `ENAME`, `ESMDIR`, the notebook `array` and any `MKFIGS_MODEL_NAME`/`MKFIGS_REPO_URL`
exports from `mkfigs.sh`; `restore` reads `ENAME`.

## What a paper repo needs

```
<paper-repo>/
├── CITATION.cff                     # authors, shown on the docs pages
├── documentation/mkdocs.yml         # pushit updates its nav: block
├── documentation/docs/pages/        # pushit writes experiment pages here
├── external/access-model-mkfigs/    # this repo, as a submodule
└── notebooks/                       # OM3: files below sit here
    └── polished-python/             # CM3: files below sit here
        ├── mkfigs.sh                # PBS script: ENAME, ESMDIR, notebook array
        ├── mkfigs_bootstrap.py      # adds the submodule to sys.path in notebooks
        ├── mkfigs_issues.py         # optional: ISSUES dict, notebook -> GitHub issue link(s)
        └── <notebook>.ipynb
```

`pushit` and `restore` find the repo root by walking up from the `mkfigs.sh` directory to the first folder
containing `.git` or `documentation/mkdocs.yml`. `mkfigs_bootstrap.py` uses a fixed path, so it
differs by one `.parent` between the two repos.

Each notebook starts with a cell tagged `parameters` (papermill replaces these values; other
variables such as CM3's `dpi` can be added):

```python
esm_file = "/g/data/.../datastore.json"   # experiment to analyse when run by hand
papermill = False
cwd = None
nbname = None
```

followed by:

```python
if not papermill:
    import nci_ipynb, os
    cwd = nci_ipynb.dir()
    nbname = nci_ipynb.name()
    os.chdir(cwd)
import mkfigs_bootstrap
from mkfigs import MkmdWriter
mkmd = MkmdWriter(esm_file, nbname, str(cwd), pm=papermill)
```

### Setting other parameters from `mkfigs.sh`

To run notebooks with values other than the defaults in their `parameters` cell (for example a
shorter averaging window for one experiment), set `MKFIGS_PARAMETERS` in `mkfigs.sh`:

```bash
export MKFIGS_PARAMETERS="NYEARS=2"                              # one parameter
export MKFIGS_PARAMETERS="NYEARS=2 averaging_period=[1908,1909]" # several, space-separated
```

Each `NAME=VALUE` is passed to every notebook in the run; the value is read as YAML, so `2` is a
number and `[1908,1909]` a list (no spaces inside a value, or quote it). Only variables a notebook
sets in its `parameters` cell are replaced (papermill warns about the others), so put any parameter
you want to vary there, not in a later cell. `esm_file`, `papermill`, `cwd` and `nbname` are set by
mkfigs and can't be overridden. `mkfigs.run` checks the list before running anything and logs it.

The landing page shows the parameters each notebook was run with, in a **Parameters** column that
appears only when some notebook was run with any. The run log and the summary list them too.

Then, to add a figure or table to the docs page:

```python
mkmd.savefig(fig, "Title", "Caption.", dpi=150)
mkmd.table("Title", df.to_markdown().split("\n"))
```

## Upgrading the pinned version (in a paper repo)

```bash
cd external/access-model-mkfigs
git fetch --tags && git checkout <tag-or-commit>
cd ../..
git add external/access-model-mkfigs
git commit -m "Bump access-model-mkfigs to <tag-or-commit>"
```

Everyone else then runs `git pull && git submodule update --init --recursive`.

## Previewing the website without Figshare

`mkfigs-preview [--ename E] [--serve] [--preview-dir DIR] [REPO]` renders the site from a run's `mkfigs_output_<ENAME>/` (finished
or still running) without uploading anything and without writing to your repo: it works on a copy of `documentation/` (uncommitted
edits included).
`pushit` runs from the paper repo's pinned engine (`external/access-model-mkfigs`, as in production) if that submodule is
initialised, otherwise from the installed package. It needs `mkdocs` and the docs plugins (`documentation/requirements.txt`) in
the current environment. It works in `<repo>-preview/` (or `--preview-dir`, which must lie outside the repo), kept between
runs so re-runs are fast. Without `--serve` it builds the site (`<repo>-preview/site`); with `--serve` it serves it on
http://127.0.0.1:8000/ and re-renders about a second after you edit the repo's `documentation/` or the run output (reload the
page). Earlier experiments' notebook pages are downloaded from Figshare in the real build, so their links show up as warnings in
`<repo>-preview/mkdocs.log`.

`mkfigs-gallery SITE_DIR ENAME OUT.html [--max-width PX] [--quality Q] [--note TEXT]` squashes a built site (e.g.
`<repo>-preview/site`) into **one self-contained HTML file**: the real header and theme, the landing page (with its run
summary tables), then every page of experiment `ENAME` with its figures and captions, and a contents list on the left.
Figures are shrunk (default 1400 px wide) and stored in the file as WebP; scripts, web fonts and rendered notebooks are left
out, and links to other pages are disabled (the run summary's Figures links jump to the right section instead). The CI
workflow attaches this file to each run so it opens straight in the browser.

`mkfigs-preview-branch --fork <YOUR FORK URL> [--branch preview/NAME] [--ename E] [REPO]` prepares a throwaway `preview/...` branch so
that ReadTheDocs can render the site online (point a ReadTheDocs project at your fork and activate the branch). It commits only
`documentation/` on top of your committed HEAD, in `<repo>-preview-branch/clone`, makes the figure links relative (ReadTheDocs serves
under `/<version>/`), keeps the real Figshare manifests, refuses organisation repos, files over 50 MB and branches not named
`preview/...`, and prints the push command instead of pushing. Never merge such a branch; delete it afterwards.

## Other models

The defaults are for ACCESS-OM3. Other paper repos set these in `mkfigs.sh`. `pushit` also reads
these `export` lines from `mkfigs.sh` on the login node, so there is nothing extra to set there:

| Setting | Purpose | Example (`access-cm3-paper-1`) |
|---|---|---|
| `export MKFIGS_MODEL_NAME=...` | Model name in the Figshare article (title, description, keywords), on each notebook's docs page, and in the site's `index.md` heading | `ACCESS-CM3` |
| `export MKFIGS_REPO_URL=...` | Paper repo link on Figshare and in the site's `index.md` | `https://github.com/ACCESS-Community-Hub/access-cm3-paper-1` |
| `export MKFIGS_DOCS_URL=...` (optional) | ReadTheDocs site linked in the git tag message. Defaults to `https://<repo-name>.readthedocs.io/` | `https://access-cm3-paper-1.readthedocs.io/` |
| `--notebooks-subdir DIR` (to `mkfigs.run`) | Notebooks are in `notebooks/DIR/` rather than `notebooks/` | `polished-python` |

`pushit` regenerates the top of `documentation/docs/pages/index.md` (heading, repo link, authors) on
every run. To keep hand-written text there, such as a list of tracking issues, wrap it in
`<!-- preamble-extra -->` ... `<!-- /preamble-extra -->` above the `<!-- experiments -->` anchor.

### Notebooks from another repo (git submodule)

A paper repo can also run another repo's notebooks against its own experiment, e.g.
`access-cm3-paper-1` runs `access-om3-paper-1`'s ocean notebooks, included as a git submodule at
`external/access-om3-paper-1`. In `mkfigs.sh`, next to the usual `array`:

```bash
om3_dir=external/access-om3-paper-1/notebooks   # from the repo root
om3_array=(
    SST
)
printf -v _all_notebooks '%s:' "${array[@]}" "${om3_array[@]/#/${om3_dir}/}"
MKFIGS_NOTEBOOKS="${MKFIGS_NOTEBOOKS:-${_all_notebooks%:}}"
```

Any `<name>_array` with a matching `<name>_dir` works. Clone with `--recurse-submodules` (the
submodule's own `external/access-model-mkfigs` is needed by its notebooks). Then:

- each such notebook runs from its own directory (so it imports the helpers next to it) and its outputs go to the
  usual `mkfigs_output_<ENAME>/` under its name, so names must be unique across all the arrays;
- `pushit` never writes into the submodule: the notebook as run (outputs stripped) goes to
  `<mkfigs.sh dir>/<repo>/<name>.ipynb`, e.g. `notebooks/polished-python/access-om3-paper-1/SST.ipynb`, and is in the
  printed `git add` for the `eval-<ENAME>` commit;
- the landing page gets a **Source** column: the upstream notebook at the commit that ran, and the as-run copy. Repos
  without such notebooks (e.g. `access-om3-paper-1` itself) get exactly the same page as before.

## Testing

```bash
pip install -e ".[dev]"
pytest
```

The testing is layered by how close each part gets to the real Figshare API
(which has no sandbox for private accounts and no way to unpublish, so most
of it runs against an in-memory fake rather than the live service):

| Layer | What it covers | Run |
|---|---|---|
| Fast / mocked | Figshare upload/reuse logic, `pushit.py`'s end-to-end flow and its `--check-figshare-*` modes, `restore.py`, `run.py`'s papermill orchestration | `pytest` |
| Live Figshare (opt-in) | Creates and deletes one real private article — never publishes | `MKFIGS_LIVE_FIGSHARE_TESTS=1 FIGSHARE_TOKEN=... pytest tests/live/` |

Coverage report:

```bash
coverage run --source=mkfigs -m pytest
coverage report -m
```

See [`tests/README.md`](tests/README.md) for a detailed walkthrough — running
individual tests, the layered structure, and the opt-in live Figshare layer.


## Releasing

- Releases of `access-model-mkfigs` are published to PyPI and GitHub Releases through the automated CD workflow.
- Package versions are derived from Git tags using `setuptools-scm`.
- Version numbers do not need to be updated manually in `pyproject.toml` or `src/mkfigs/__init__.py`.
- Conda publishing is currently disabled.
- Downstream paper repositories ([access-om3-paper-1](https://github.com/ACCESS-Community-Hub/access-om3-paper-1) and [access-cm3-paper-1](https://github.com/ACCESS-Community-Hub/access-cm3-paper-1)) currently use `access-model-mkfigs` as a pinned Git submodule. Migration to the PyPI package is planned in separate follow-up PRs after the initial release.


### Release procedure

1. Update `HISTORY.rst` with the changes for the new release.
2. Open a PR against `master` and ensure CI passes before merging.
3. Merge the PR into `master`.
4. Create and push a version tag from `master`:

   ```bash
   git checkout master
   git pull --ff-only
   git tag -a v0.1.0 -m "Release v0.1.0"
   git push origin v0.1.0
   ```

5. The CD workflow automatically runs CI, builds and publishes the package to PyPI, and creates a GitHub Release.
6. Verify the release on PyPI and GitHub, then test installation:
   ```bash
   python3 -m pip install access-model-mkfigs==0.1.0
   python3 -c "import mkfigs; print(mkfigs.__version__)"
   ```

Published tags should not be moved or overwritten. Downstream paper repositories can update their pinned Git submodule independently until they migrate to the PyPI package.
