#!/usr/bin/env bash
# Read-only. Never take an evidence location, reviewer or target pin from dispatch.
set -euo pipefail
umask 077
exec 3>&2 >/dev/null 2>&1
reason='event or attempt'
trap 'echo "::error::Stack admission refused: $reason." >&3' ERR
[[ $GITHUB_REPOSITORY == pazfernando/acquiring-simulator && $GITHUB_REPOSITORY_ID == 1464183820 ]]
[[ $GITHUB_REPOSITORY_OWNER_ID == 819418 && $GITHUB_REF_PROTECTED == true && $GITHUB_RUN_ATTEMPT == 1 ]]
[[ $GITHUB_SHA =~ ^[0-9a-f]{40}$ && $GITHUB_RUN_ID =~ ^[1-9][0-9]*$ ]]
case "$OPERATION:$TARGET" in
  INSTALL:test)
    caller=deploy-product.yml
    [[ $DELIVERY_GROUP == application && $TF_WORKSPACE == default && ( $GITHUB_EVENT_NAME == workflow_run || $GITHUB_EVENT_NAME == workflow_dispatch ) && $GITHUB_SHA == "$CANDIDATE_SHA" ]] ;;
  FOUNDATION:test)
    caller=deploy-foundation.yml
    [[ $DELIVERY_GROUP == foundation && $GITHUB_EVENT_NAME == workflow_dispatch && $TF_WORKSPACE == default ]] ;;
  TEARDOWN:test)
    caller=teardown.yml
    [[ $GITHUB_EVENT_NAME == workflow_dispatch && $TF_WORKSPACE == default ]]
    [[ $CONFIRM == "DELETE $TARGET $DELIVERY_GROUP ALL DATA NO NEW BACKUPS" ]] ;;
  *) false ;;
esac
[[ $GITHUB_WORKFLOW_REF == "$GITHUB_REPOSITORY/.github/workflows/$caller@$GITHUB_REF" ]]
[[ $BASE_DOMAIN == "$TARGET.acq-sim.cloudio.click" && $DNS_ZONE_ID =~ ^Z[A-Z0-9]{1,32}$ ]]
if [[ $TARGET == test ]]; then
  [[ $GITHUB_REF == refs/heads/main ]]
  [[ $DELIVERY_GROUP == foundation || $DELIVERY_GROUP == application ]]
  [[ $AWS_ACCOUNT_ID == 650251690024 && $AWS_ROLE_ARN == "arn:aws:iam::650251690024:role/github-oidc-$DELIVERY_GROUP" ]]
  [[ $AWS_REGION == us-east-2 && $TF_STATE_REGION == us-east-1 && $TF_STATE_KEY == "env/test/$DELIVERY_GROUP/terraform.tfstate" ]]
  [[ $TF_STATE_BUCKET == acq-sim-tfstate-650251690024-us-east-1-an && $DNS_ZONE_ID == Z04859459S1V8RXNLR90 ]]
else
  [[ $GITHUB_REF =~ ^refs/tags/v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
  reason='PROD requires a distinct verified public zone and production backend'
  [[ $DNS_ZONE_ID != Z04859459S1V8RXNLR90 && $AWS_REGION == us-east-1 && $TF_STATE_KEY == env/production/terraform.tfstate ]]
fi
repo="repos/$GITHUB_REPOSITORY"
work="$RUNNER_TEMP/direct-bundle"
tmp=$(mktemp -d "$RUNNER_TEMP/authority.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
get() { gh api "$repo/$1" | jq -es 'select(length==1) | .[0]'; }
reason='stale or unprotected revision'
main=$(get branches/main | jq -er 'select(.protected==true)|.commit.sha')
[[ $(git rev-parse HEAD) == "$main" ]]
if [[ $TARGET == test ]]; then
  [[ $main == "$GITHUB_SHA" ]]
  if [[ $DELIVERY_GROUP == foundation ]]; then
    reason='missing successful protected main CI for Foundation'
    get "actions/workflows/ci.yml" | jq -e 'select(.state=="active" and .path==".github/workflows/ci.yml")' > "$tmp/ci"
    get "actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=$GITHUB_SHA" |
      jq -e --slurpfile wf "$tmp/ci" 'select(.total_count==1 and (.workflow_runs|length)==1) |
        .workflow_runs[0] | select(.workflow_id==$wf[0].id and .event=="push" and .head_branch=="main" and
        .path==".github/workflows/ci.yml" and .head_sha==env.GITHUB_SHA and .repository.id==1464183820 and
        .head_repository.id==1464183820 and .status=="completed" and .conclusion=="success") |
        {id,run_attempt,head_sha}' > "$tmp/source"
    if [[ -d $work ]]; then
      if [[ -f $work/ci ]]; then cmp "$tmp/source" "$work/ci"; else cp "$tmp/source" "$work/ci"; fi
    fi
  fi
  if [[ $OPERATION == INSTALL ]]; then
    reason='duplicate writer, consumed attempt or uncertain previous effects'
    get "actions/workflows/deploy-product.yml/runs?head_sha=$GITHUB_SHA&per_page=100" > "$tmp/runs"
    jq -e '.total_count==(.workflow_runs|length) and
      ([.workflow_runs[]|select((.id|tostring)==env.GITHUB_RUN_ID)]|length==1) and
      all(.workflow_runs[]; (.id|tostring)==env.GITHUB_RUN_ID or
        (.status=="completed" and (.conclusion|IN("failure","success")) and .run_attempt==1 and (.id|type=="number")))' "$tmp/runs"
    jq -r '.workflow_runs[]|select((.id|tostring)!=env.GITHUB_RUN_ID)|.id' "$tmp/runs" > "$tmp/previous"
    while read -r previous; do
      # Allow only never-approved runs with no writer effects, including a scope hold.
      get "actions/runs/$previous/approvals" | jq -e '.==[]'
      get "actions/runs/$previous/jobs?filter=all&per_page=100" | jq -e '
        .total_count==(.jobs|length) and
        (([.jobs[]|select(.name|contains("TEST INSTALL (PLAN + APPLY"))]|
          length==1 and .[0].conclusion=="skipped" and (.[0].steps//[])==[]) or
         (any(.jobs[];.name=="candidate" and .conclusion=="success") and
          all(.jobs[];.name=="candidate" or (.conclusion=="skipped" and (.steps//[])==[]))) or
         (any(.jobs[];.name=="candidate" and .conclusion=="failure" and
            any(.steps[];.name=="Require successful protected main CI push completion" and .conclusion=="failure"))
          and all(.jobs[];.name=="candidate" or (.conclusion=="skipped" and (.steps//[])==[]))))'
    done < "$tmp/previous"
    reason='expired artifact or stale CI attempt'
    get "actions/artifacts/$ARTIFACT_ID" | jq -e --slurpfile a "$work/item" '.==$a[0] and .expired==false and (.expires_at|fromdate)>now'
    get "actions/runs/$CI_RUN_ID" | jq -e --slurpfile event "$GITHUB_EVENT_PATH" '
      .run_attempt==($event[0].workflow_run.run_attempt // ($event[0].inputs.ci_attempt|tonumber)) and .head_sha==env.GITHUB_SHA and .conclusion=="success"
      and .head_branch=="main" and .event=="push" and .path==".github/workflows/ci.yml"'
  fi
else
  get "git/ref/tags/${GITHUB_REF#refs/tags/}" > "$tmp/tag"
  jq -e '.ref==env.GITHUB_REF and (.object.sha|test("^[0-9a-f]{40}$")) and
    (.object.type=="tag" or (.object.type=="commit" and .object.sha==env.GITHUB_SHA))' "$tmp/tag"
  gh api "$repo/git/matching-refs/tags/v?per_page=100" --paginate --slurp |
    jq -e --slurpfile tag "$tmp/tag" '
      def version: sub("^refs/tags/v";"")|split(".")|map(tonumber);
      add | ([.[]|select(.ref==env.GITHUB_REF)]|length==1 and .[0].object==$tag[0].object) and
      all(.[]; (.ref|test("^refs/tags/v(0|[1-9][0-9]{0,8})(\\.(0|[1-9][0-9]{0,8})){2}$"))
        and (.ref|version)<=(env.GITHUB_REF|version))'
  get "commits/${GITHUB_REF#refs/tags/}" | jq -e '.sha==env.GITHUB_SHA'
  get "compare/$GITHUB_SHA...$main" | jq -e '.merge_base_commit.sha==env.GITHUB_SHA and
    (.files|type=="array" and length<300 and all(.[];
      ([.filename,.previous_filename]|all(.==null or (test("^(infra/|console-ui/|scripts/stack-|\\.github/workflows/)")|not)))))'
  gh api "$repo/rulesets?includes_parents=true&per_page=100" --paginate --slurp |
    jq -er '.[][]|select(.target=="tag" and .enforcement=="active")|.id|numbers' > "$tmp/ids"
  while read -r id; do
    [[ $id =~ ^[1-9][0-9]*$ ]]
    get "rulesets/$id" | jq -e --argjson id "$id" 'select(.id==$id)' >> "$tmp/rules"
  done < "$tmp/ids"
  jq -es '
    map(select(.target=="tag" and .enforcement=="active" and .conditions.ref_name.exclude==[]
      and any(.conditions.ref_name.include[];.=="~ALL" or .=="refs/tags/v*"))) |
    any(.[];any(.rules[];.type=="creation")) and
    any(.[];.bypass_actors==[] and (.rules|map(.type)|contains(["deletion","update"]) and (index("creation")==null)))' "$tmp/rules"
  for path in .github/workflows/teardown.yml scripts/stack-{authority,checks}.sh scripts/stack-effects.jq; do
    get "contents/$path?ref=$GITHUB_SHA" | jq -e --arg blob "$(git rev-parse "HEAD:$path")" '.sha==$blob'
  done
fi
reason='run, Environment or reviewer controls'
get "actions/runs/$GITHUB_RUN_ID" > "$tmp/run"
jq -e --arg path ".github/workflows/$caller" '
 .repository.id==1464183820 and .head_repository.id==1464183820 and .path==$path
 and .status=="in_progress" and .run_attempt==1 and .event==env.GITHUB_EVENT_NAME
 and .head_sha==env.GITHUB_SHA and (now-(.created_at|fromdate) | .>=0 and .<7200)' "$tmp/run"
get "environments/$TARGET" > "$tmp/env"
jq -e '.name==env.TARGET and .can_admins_bypass==false and .deployment_branch_policy.custom_branch_policies==true
 and ([.protection_rules[]|select(.type=="required_reviewers")]| length==1 and .[0].prevent_self_review==false
 and (.[0].reviewers|length>0 and all(.[];.type=="User" and .reviewer.type=="User")))' "$tmp/env"
get "environments/$TARGET/deployment-branch-policies?per_page=100" |
  jq -e '.total_count==1 and (.branch_policies|length==1) and (.branch_policies[0] |
    if env.TARGET=="test" then .type=="branch" and .name=="main" else .type=="tag" and .name=="v[0-9]*.[0-9]*.[0-9]*" end)'
if [[ $TARGET == prod ]]; then
  # The Environment review precedes PLAN. It cannot authorize that apply.
  reason='PROD tag creator, accepted TEST digest and separate infrastructure apply authorization unverified (FER-3:117)'
  false
fi
if [[ $OPERATION != INSTALL && ${1:-} == preflight ]]; then exit 0; fi
reason='missing, rejected or ineligible manual review'
get "actions/runs/$GITHUB_RUN_ID/approvals" > "$tmp/reviews"
reviewer=$(jq -er --slurpfile e "$tmp/env" '
 select(length==1)|.[0]|select(.state=="approved" and .user.type=="User"
 and (.environments|length==1 and .[0].id==$e[0].id and .[0].name==env.TARGET))
 | .user as $u | select(any($e[0].protection_rules[]|select(.type=="required_reviewers")|.reviewers[];
 .reviewer.id==$u.id and .reviewer.login==$u.login)) | .user.login |select(test("\\A[A-Za-z0-9-]+\\z"))' "$tmp/reviews")
get "collaborators/$reviewer/permission" | jq -e '.permission|IN("admin","maintain","write")'
if [[ -f $work/reviews ]]; then
  cmp "$work/reviews" "$tmp/reviews"
  cmp "$work/environment" "$tmp/env"
else
  cp "$tmp/reviews" "$work/reviews"
  cp "$tmp/env" "$work/environment"
  printf '%s %s approved by %s; run %s attempt 1; verified %s UTC\n' "$TARGET" "$OPERATION" "$reviewer" "$GITHUB_RUN_ID" "$(date -u +%FT%T)" >> "$GITHUB_STEP_SUMMARY"
fi
