#!/bin/bash
# Gadi side of .github/workflows/mkfigs.yml, run on a login node over SSH:
#
#   mkfigs_ci.sh STATE_DIR COMMAND
#
# STATE_DIR (<checkout>.ci) holds ci.env (settings written by the workflow), this script, and what the run
# leaves behind (job id, git plan, git bundle). Commands, in the order the workflow uses them:
#
#   prepare  MODE=new: check out the paper repo at the workflow's commit (SHA, on main).
#            MODE=update, or MODE=preview of a published experiment: check out its eval-<ENAME>
#            branch (or latest tag), take ONLY the listed notebooks from SHA (main for update, any
#            branch for preview; everything else, mkfigs.sh and the pinned access-model-mkfigs
#            included, stays as published), and restore the earlier results (mkfigs.restore).
#            MODE=preview of an unpublished experiment: check out SHA.
#            Then point mkfigs.sh at the experiment (mkfigs.set_experiment), and write run.json
#            (BASE, ESMDIR, MKFIGS_COMMIT) and changes.patch (the edits on top of BASE) for the
#            workflow's preview build
#   submit   qsub the notebooks: one job each with mkfigs.submit if the repo supports it,
#            else one `qsub mkfigs.sh`. Prints jobid=<the job to wait for>
#   status   prints state=<PBS state> exit=<exit status> for that job
#   publish  mkfigs.pushit (Figshare upload + docs pages), then mkfigs.pushit --publish (integrity
#            check, publish), then commit and tag as the git plan says, and bundle the new branch
#            and tag for the workflow to push
#
# The login-environment fallback, qstat parsing and paper-repo fetch/checkout follow access-om3-live's
# gadi/submit.sh (https://github.com/chrisb13/access-om3-live).
#
# publish reads the Figshare token from stdin, so it never appears in a command line (visible
# to other users of the login node) or a file. Nothing else here talks to Figshare.
set -euo pipefail
STATE=$1 CMD=$2   # (MODE, from ci.env, is the run's mode: new, update or preview)
if [[ $CMD == publish ]]; then
    approved=${3:?Missing approved preview digest}
    # Locate the output from the validated caller settings before loading ci.env.
    relative=$(python3 -c 'import json, sys
r = json.load(open(sys.argv[1]))
print(r["directory"] + "/mkfigs_output_" + r["experiment"])' "$STATE/request.json")
    snapshot() { python3 "$STATE/snapshot.py" "$STATE" "$1/$relative"; }
    [[ $(snapshot "${STATE%.ci}") == "$approved" ]] || { echo "Preview inputs changed" >&2; exit 1; }
fi
# shellcheck source=/dev/null
source "$STATE/ci.env"   # MODE WORK REPO REF SHA ENAME ESMDIR NOTEBOOKS NB_DIR PROJECT RUN_URL ACTOR ACTOR_ID MKFIGS_SHA PARAMETERS
PARAMETERS=${PARAMETERS:-}   # blank: keep mkfigs.sh's (a new experiment's mkfigs.sh normally has none)
MKFIGS_SHA=${MKFIGS_SHA:-}   # blank: the submodule commit pinned at SHA
ESMDIR=${ESMDIR:-}           # blank (update mode only): the one the published experiment used
MKFIGS_DIR=external/access-model-mkfigs
CHECKOUT=${STATE%.ci}   # the workflow puts STATE next to the checkout: <checkout>.ci

# Non-interactive SSH gets PATH=/bin:/usr/bin; load the login environment for module/qsub.
if ! command -v qsub >/dev/null || ! command -v module >/dev/null; then
    set +eu
    # shellcheck source=/dev/null
    source /etc/profile >/dev/null 2>&1
    set -eu
fi

load_python() {   # the conda module mkfigs.sh itself loads, and the repo's pinned mkfigs
    local line loaded=no
    local -a words
    while IFS= read -r line || [[ -n $line ]]; do
        read -ra words <<< "${line%%#*}"
        [[ ${words[0]:-} == module ]] || continue
        case ${words[1]:-} in
            purge) [[ ${#words[@]} == 2 ]] || exit 1 ;;
            use|load)
                [[ ${#words[@]} == 3 && ${words[2]} =~ ^[a-zA-Z0-9_./+-]+$ ]] || {
                    echo "Expected a single literal module argument" >&2; exit 1;
                }
                if [[ ${words[1]} == load ]]; then loaded=yes; fi ;;
            *) continue ;;
        esac
        module "${words[@]:1}" </dev/null || { echo "Module command failed: $line" >&2; exit 1; }
    done < "$CHECKOUT/$NB_DIR/mkfigs.sh"
    [[ $loaded == yes ]] || { echo "No module load in mkfigs.sh" >&2; exit 1; }
    export PYTHONPATH="$CHECKOUT/$MKFIGS_DIR/src${PYTHONPATH:+:$PYTHONPATH}"
}

read_token() {
    IFS= read -r FIGSHARE_TOKEN || true
    [ -n "${FIGSHARE_TOKEN:-}" ] || { echo "no Figshare token on stdin" >&2; exit 1; }
    export -n FIGSHARE_TOKEN
}

# The name may contain regex punctuation and may prefix another experiment.
latest_render() {
    local ref tag serial
    while read -r oid ref; do
        tag=${ref#refs/tags/}
        serial=${tag#"$ENAME-"}
        if [[ $tag == "$ENAME-"* && $serial =~ ^[0-9]{4}\.[0-9]{2}\.[0-9]{3}$ ]]; then
            echo "$tag $oid"
        fi
    done | LC_ALL=C sort | tail -1
}

remote_snapshot() {
    remote_eval=$(git ls-remote --heads origin "refs/heads/eval-$ENAME" | cut -f1)
    render=$(git ls-remote --tags --refs origin "refs/tags/$ENAME-*" | latest_render)
    published_tag=${render%% *}
}

case $CMD in
prepare)
    mkdir -p "$(dirname "$CHECKOUT")"
    [[ ! -e $CHECKOUT ]] || { echo "Run already prepared" >&2; exit 1; }
    git clone -q "https://github.com/$REPO.git" "$CHECKOUT"
    cd "$CHECKOUT"
    git fetch -q --force --tags origin "$SHA"
    remote_snapshot
    printf '%s\n%s\n' "$remote_eval" "$render" > "$STATE/refs"
    published=$([ -n "$remote_eval$published_tag" ] && echo yes || echo no)

    case $MODE/$published in
    update/no)
        echo "$ENAME has not been published (no eval-$ENAME branch or $ENAME-* tag): use 'new experiment'." >&2
        exit 1 ;;
    new/yes)
        echo "$ENAME is already published: use 'update a published experiment' (or 'preview a branch')." >&2
        exit 1 ;;
    esac
    if [ "$published" = yes ]; then   # update, or a preview of a published experiment
        if [ -n "$remote_eval" ]; then
            BASE=$remote_eval; from="eval-$ENAME"
            git fetch -q origin "$BASE"
        else   # older experiments may have only a tag
            BASE=$(git rev-parse "${render##* }^{commit}"); from=$published_tag
        fi
    else
        BASE=$SHA; from="$REF"
    fi
    git checkout -q --force --detach "$BASE"
    git submodule -q update --init --recursive --force   # 'pinned': the version BASE records
    echo "Paper repo: $REPO at ${BASE:0:7} ($from), in $CHECKOUT"

    if [ "$published" = yes ]; then
        # The datastore the published experiment used, unless a new one was given.
        if [ -z "$ESMDIR" ]; then
            line=$(grep -E '^[[:space:]]*ESMDIR=' "$NB_DIR/mkfigs.sh" | tail -1) || {
                echo "No active ESMDIR in $from. Supply esm_file." >&2; exit 1;
            }
            ESMDIR=${line#*=}; ESMDIR=${ESMDIR%%[[:space:]#]*}; ESMDIR=${ESMDIR//\"/}
            ESMDIR=${ESMDIR//\$\{ENAME\}/$ENAME}; ESMDIR=${ESMDIR//\$ENAME/$ENAME}
            [[ $ESMDIR =~ ^/(g/data|scratch)/[a-z0-9]+/[A-Za-z0-9._+/-]+\.json$ ]] \
                || { echo "could not read a datastore path from $from's mkfigs.sh (got '$ESMDIR'): give one" >&2; exit 1; }
        fi
        # ONLY the listed notebooks come from SHA; everything else stays as published.
        [ -n "$NOTEBOOKS" ] || { echo "list the notebooks to run" >&2; exit 1; }
        paths=()
        for nb in $NOTEBOOKS; do
            git cat-file -e "$SHA:$NB_DIR/$nb.ipynb" 2>/dev/null \
                || { echo "$NB_DIR/$nb.ipynb is not on $REF" >&2; exit 1; }
            paths+=("$NB_DIR/$nb.ipynb")
        done
        git checkout -q "$SHA" -- "${paths[@]}"
        echo "Notebooks from $REF (${SHA:0:7}): $NOTEBOOKS"
    fi
    if [ -n "$MKFIGS_SHA" ] && [ "$(git -C "$MKFIGS_DIR" rev-parse HEAD)" != "$MKFIGS_SHA" ]; then
        git -C "$MKFIGS_DIR" fetch -q origin "$MKFIGS_SHA"
        git -C "$MKFIGS_DIR" checkout -q --detach "$MKFIGS_SHA"
    fi
    echo "access-model-mkfigs: $(git -C "$MKFIGS_DIR" describe --tags --always)" \
         "($([ -n "$MKFIGS_SHA" ] && echo "chosen in the form" || echo "pinned: as recorded on $from"))"
    echo "Datastore: $ESMDIR"

    [ -r "$ESMDIR" ] || { echo "cannot read the datastore $ESMDIR (as ${USER:-the Gadi user})" >&2; exit 1; }

    [[ ! -e "$CHECKOUT/$NB_DIR/mkfigs_output_$ENAME" ]] || { echo "Unexpected existing output" >&2; exit 1; }
    load_python
    python3 -c 'import mkfigs.set_experiment, mkfigs.gallery, mkfigs.pushit' || {
        echo "mkfigs import failed. Check the traceback, environment and pinned version." >&2; exit 1; }
    cd "$CHECKOUT/$NB_DIR"
    # shellcheck disable=SC2086  # NOTEBOOKS is a validated, space-separated list
    python3 -m mkfigs.set_experiment --ename "$ENAME" --esmdir "$ESMDIR" --note "$RUN_URL" \
        ${NOTEBOOKS:+--notebooks $NOTEBOOKS} ${PARAMETERS:+--parameters $PARAMETERS}
    python3 -c 'from mkfigs.pushit import parse_mkfigs_sh; print(*parse_mkfigs_sh()[2], sep="\n")' > "$STATE/requested.txt"
    python3 "$STATE/selection.py" "$STATE/requested.txt" "$NOTEBOOKS"
    # The parameters this run uses (given, or kept from mkfigs.sh), for the run summary.
    run_parameters=$(python3 - <<'PY'
import re
import shlex

parameters = ""
for line in open("mkfigs.sh"):
    if re.match(r"^\s*(export\s+)?MKFIGS_PARAMETERS=", line):
        assignment, = shlex.split(line.split("=", 1)[1], comments=True)
        if any(c in assignment for c in "$\x60\n\r"):
            raise SystemExit("Expected literal MKFIGS_PARAMETERS")
        parameters = assignment
print(parameters)
PY
)
    if [ "$published" = yes ]; then
        python3 -m mkfigs.restore --ename "$ENAME"
        python3 "$STATE/selection.py" "$STATE/requested.txt" "$NOTEBOOKS" \
            "mkfigs_output_$ENAME" "$CHECKOUT/documentation/docs/pages/experiments/$ENAME/notebooks_urls.json"
    fi
    cd "$CHECKOUT"
    git --no-pager diff --stat "$BASE" -- . ":(exclude)$MKFIGS_DIR"
    git diff --binary "$BASE" -- . ":(exclude)$MKFIGS_DIR" > "$STATE/changes.patch"
    python3 -c 'import json, sys
print(json.dumps(dict(zip(("base", "esmdir", "mkfigs_commit", "parameters", "published", "source", "url"), sys.argv[1:]))))' \
        "$BASE" "$ESMDIR" "$(git -C "$MKFIGS_DIR" rev-parse HEAD)" "$run_parameters" "$published" "$SHA" "$RUN_URL" > "$STATE/run.json"
    ;;

submit)
    cd "$CHECKOUT/$NB_DIR"
    load_python
    export PROJECT
    if [ -f "$CHECKOUT/$MKFIGS_DIR/src/mkfigs/submit.py" ] \
       && grep -q 'MKFIGS_NOTEBOOKS:-' mkfigs.sh; then
        # One job per notebook plus a summary job that waits for all of them: wait for that.
        python3 -m mkfigs.submit | tee "$STATE/submission.log" >&2
        out=$(cat "$STATE/submission.log")
        job=$(sed -n 's/^ *-> *//p' <<< "$out" | tail -1)
    else
        echo "Running all notebooks in one job (qsub mkfigs.sh)" >&2
        job=$(qsub -P "$PROJECT" mkfigs.sh)
    fi
    [[ $job =~ ^[0-9]+([.][A-Za-z0-9_.-]+)?$ ]] || { echo "could not read a job id from qsub" >&2; exit 1; }
    echo "$job" > "$STATE/jobid"
    echo "jobid=$job"
    ;;

status)
    job=$(cat "$STATE/jobid")
    info=$(qstat -xf "$job") || { echo "PBS could not query $job" >&2; exit 1; }
    state=$(awk -F' = ' '/job_state/ {print $2}' <<< "$info")
    code=$(awk -F' = ' '/Exit_status/ {print $2}' <<< "$info")
    echo "job=$job state=${state:-unknown} exit=${code:-}"
    ;;

publish)
    read_token
    BASE=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["base"])' "$STATE/run.json")
    cd "$CHECKOUT"
    [[ $MODE == new || $MODE == update ]] || { echo "Cannot publish this mode" >&2; exit 1; }
    remote_snapshot
    if ! printf '%s\n%s\n' "$remote_eval" "$render" | cmp -s - "$STATE/refs"; then
        echo "Published branch or render tag changed. Prepare a new preview." >&2
        exit 1
    fi
    # Rebuild from the same base and patch as the runner. Keep the reviewed
    # checkout unchanged when pushit rewrites documentation and notebooks.
    original=$CHECKOUT
    exec 9>"$STATE/publication.lock"
    flock -n 9 || { echo "Publication already in progress" >&2; exit 1; }
    publication_digest() { python3 "$STATE/snapshot.py" "$STATE" "$CHECKOUT" --publication; }
    if [[ ! -f $STATE/uploaded ]]; then
        # A failed clone or private upload can be retried from a fresh copy.
        CHECKOUT=$(mktemp -d "$STATE/publication.XXXXXXXX")
        echo "$CHECKOUT" > "$STATE/publication-path"
        git clone -q --no-checkout "https://github.com/$REPO.git" "$CHECKOUT"
        cd "$CHECKOUT"
        git fetch -q origin "$BASE"
        git checkout -q --detach "$BASE"
        git submodule -q update --init --recursive
        revision=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["mkfigs_commit"])' "$STATE/run.json")
        if [[ $(git -C "$MKFIGS_DIR" rev-parse HEAD) != "$revision" ]]; then
            git -C "$MKFIGS_DIR" fetch -q origin "$revision"
            git -C "$MKFIGS_DIR" checkout -q --detach "$revision"
        fi
        if [[ -s $STATE/changes.patch ]]; then git apply --index --binary "$STATE/changes.patch"; fi
        cp -a "$original/$relative" "$CHECKOUT/$relative"
        [[ $(snapshot "$CHECKOUT") == "$approved" ]] || { echo "Publication copy changed" >&2; exit 1; }
    else
        CHECKOUT=$(cat "$STATE/publication-path")
        [[ $(cat "$STATE/uploaded") == "$approved" ]] || exit 1
        current=$(publication_digest)
        [[ $current == "$(cat "$STATE/uploaded-tree")" ]] || { echo "Publication checkout changed" >&2; exit 1; }
    fi
    cd "$CHECKOUT/$NB_DIR"
    load_python
    plan="$STATE/plan.json"
    field() { python3 -c 'import json, sys; v = json.load(open(sys.argv[1]))[sys.argv[2]]; print("\n".join(v) if isinstance(v, list) else v)' "$plan" "$1"; }

    if [[ ! -f $STATE/uploaded ]]; then
        git check-ref-format "refs/heads/eval-$ENAME"
        FIGSHARE_TOKEN="$FIGSHARE_TOKEN" python3 -m mkfigs.pushit --ename "$ENAME"
        # The private upload legitimately rewrites Markdown and its manifest.
        publication_digest > "$STATE/uploaded-tree"
        echo "$approved" > "$STATE/uploaded"
    fi
    if [[ ! -s $plan ]]; then
        if [[ -f $STATE/publish-started ]]; then
            echo "Publication outcome unknown. Check Figshare before retrying (see README)." >&2
            exit 1
        fi
        echo "$approved" > "$STATE/publish-started"
        FIGSHARE_TOKEN="$FIGSHARE_TOKEN" python3 -m mkfigs.pushit --publish --ename "$ENAME" --git-plan "$plan.tmp"
        mv "$plan.tmp" "$plan"
    fi
    unset FIGSHARE_TOKEN
    cd "$CHECKOUT"
    branch=$(field branch)
    tag=$(field tag)
    serial=${tag#"$ENAME-"}
    [[ $branch == "eval-$ENAME" && $tag == "$ENAME-"* && $serial =~ ^[0-9]{4}\.[0-9]{2}\.[0-9]{3}$ ]] || exit 1
    who=(-c "user.name=$ACTOR" -c "user.email=$ACTOR_ID+$ACTOR@users.noreply.github.com")
    if [[ $(git rev-parse HEAD) == "$BASE" ]]; then
        git switch -q -C "$branch"
        field files > "$STATE/stage"
        field recommended_files >> "$STATE/stage"
        while IFS= read -r f; do
            if [ -e "$f" ] || git ls-files --error-unmatch -- "$f" >/dev/null 2>&1; then git add -- "$f"; fi
        done < "$STATE/stage"
        git add -- "$MKFIGS_DIR"
        mkfigs_version=$(git -C "$MKFIGS_DIR" describe --tags --always)
        message=$(field commit_message)
        git "${who[@]}" commit -q -m "$message" \
            -m "Made by $RUN_URL with access-model-mkfigs $mkfigs_version."
    fi
    [[ $(git rev-parse HEAD^) == "$BASE" && $(git symbolic-ref HEAD) == "refs/heads/$branch" ]] || exit 1
    if ! git show-ref --verify --quiet "refs/tags/$tag"; then
        message=$(field tag_message)
        git "${who[@]}" tag -a "$tag" -m "$message"
    fi
    [[ $(git rev-parse "refs/tags/$tag^{commit}") == "$(git rev-parse HEAD)" ]] || exit 1
    git bundle create -q "$STATE/result.bundle" "refs/heads/$branch" "refs/tags/$tag" "^$BASE"
    echo "bundle written: $STATE/result.bundle"
    ;;

*)
    echo "unknown command: $CMD" >&2; exit 2 ;;
esac
