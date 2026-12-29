#!/usr/bin/env bash
# Use the candidate shell directly from deploy-product. No real API, tokens or AWS.
set -euo pipefail
umask 077
export RUNNER_TEMP
RUNNER_TEMP=$(mktemp -d)
trap 'rm -rf "$RUNNER_TEMP"' EXIT
export GITHUB_REPOSITORY=pazfernando/acquiring-simulator SOURCE_RUN=41 SOURCE_ATTEMPT=2
export SOURCE_SHA=1111111111111111111111111111111111111111
export GITHUB_STEP_SUMMARY=$RUNNER_TEMP/summary GITHUB_OUTPUT=$RUNNER_TEMP/output
export TF_VAR_bundle=$RUNNER_TEMP/bundle GITHUB_EVENT_NAME=workflow_run
export TF_DATA_DIR=$RUNNER_TEMP/terraform
awk '/^      - id: ci$/ {ci=1} ci && /^        run: \|$/ {active=1;next}
     active && NF && !/^          / {exit} active {print substr($0,11)}' \
     .github/workflows/deploy-product.yml > "$RUNNER_TEMP/select"
grep -q 'candidate=%s' "$RUNNER_TEMP/select"
module=$PWD/infra/terraform-stack/modules/lambda-package
cd "$RUNNER_TEMP"
mkdir -p bundle/{console,lambda}
for kind in console lambda; do
  file=bundle/$kind/$kind.zip
  echo "$kind" > "$kind.txt"
  zip -q "$file" "$kind.txt"
  sha=$(sha256sum "$file" | cut -d' ' -f1)
  encoded=$(openssl dgst -sha256 -binary "$file"|base64 -w0)
  jq -n --arg k "$kind" --arg hash "$sha" --arg b "$encoded" \
    '{kind:$k,artifact:($k+".zip"),sha256:$hash,sha256_b64:$b}' > "bundle/$kind/artifact-manifest.json"
  jq -n --arg k "$kind" --arg sha "$sha" --arg digest "$(sha256sum "bundle/$kind/artifact-manifest.json"|cut -d' ' -f1)" \
    '{path:($k+"/"+$k+".zip"),manifest_path:($k+"/artifact-manifest.json"),manifest_sha256:$digest,sha256:$sha}' > "$kind.json"
done
jq -n --slurpfile l lambda.json --slurpfile c console.json \
  '{packages:{console:$c[0],lambda:$l[0]},workflow_run_attempt:"1",workflow_run_id:env.SOURCE_RUN,
    source_commit:env.SOURCE_SHA,source_ref:"refs/heads/main",repository:env.GITHUB_REPOSITORY,
    workflow_ref:(env.GITHUB_REPOSITORY+"/.github/workflows/ci.yml@refs/heads/main")}' > bundle/release-manifest.json
(cd bundle; zip -qr ../artifact.zip .)
jq -n --arg sha "$(sha256sum artifact.zip|cut -d' ' -f1)" --argjson bytes "$(stat -c %s artifact.zip)" \
  '{id:73,name:("bundle-"+env.SOURCE_SHA+"-"+env.SOURCE_RUN),expired:false,created_at:(now|todate),
    expires_at:((now+3600)|todate),size_in_bytes:$bytes,digest:("sha256:"+$sha),
    workflow_run:{id:41,head_sha:env.SOURCE_SHA,head_branch:"main",repository_id:1464183820,head_repository_id:1464183820}}' > item
gh() {
  local path=${!#}
  case "${path#repos/$GITHUB_REPOSITORY/}" in
    branches/main) jq -n '{protected:true,commit:{sha:env.SOURCE_SHA}}' ;;
    actions/workflows/ci.yml) echo '{"id":52,"state":"active","path":".github/workflows/ci.yml"}' ;;
    actions/workflows/ci.yml/runs\?*)
      jq -n '{total_count:1,workflow_runs:[{id:41,workflow_id:52,head_sha:env.SOURCE_SHA,run_attempt:2,
        path:".github/workflows/ci.yml",repository:{id:1464183820},head_repository:{id:1464183820},
        head_branch:"main",event:"push",status:"completed",conclusion:"success"}]}' ;;
    actions/runs/41/jobs\?filter=latest*)
      jq -n '{total_count:1,jobs:[{name:"Delivery scope",head_sha:env.SOURCE_SHA,conclusion:"success",
        steps:[{name:"Application changed",conclusion:env.app},{name:"Foundation changed",conclusion:env.infra}]}]}' ;;
    actions/runs/41/jobs\?filter=all*)
      jq -n '[{total_count:1,jobs:[{name:"Build release artifact (main only)",id:100,run_id:41,
        run_attempt:1,head_sha:env.SOURCE_SHA,status:"completed",conclusion:"success",
        steps:[{name:"Store complete release bundle",status:"completed",conclusion:"success",
                started_at:((now-120)|todate),completed_at:((now+120)|todate)},
               {name:"Verify stored release bundle",status:"completed",conclusion:"success"}]}]}]' ;;
    actions/runs/41/artifacts\?*) jq '{total_count:1,artifacts:[.]}' "$RUNNER_TEMP/item" ;;
    actions/artifacts/73) cat "$RUNNER_TEMP/item" ;;
    actions/artifacts/73/zip) cat "$RUNNER_TEMP/artifact.zip" ;;
    *) return 9 ;;
  esac
}
export -f gh
export app=skipped infra=skipped
for pair in skipped:skipped skipped:success success:success; do
  : > output
  app=${pair%:*} infra=${pair#*:} bash select
  test ! -s output
done
export app=success
bash select
expected=41:73:$(sha256sum bundle/release-manifest.json|cut -d' ' -f1)
grep -Fxq "candidate=$expected" output
mv output automatic
GITHUB_EVENT_NAME=workflow_dispatch infra=success bash select
cmp automatic output
if SOURCE_ATTEMPT=3 bash select 2>err; then exit 1; fi
grep -q 'Deployment admission rejected' err
printf tamper >> artifact.zip
if bash select 2>err; then exit 1; fi
grep -q 'Deployment admission rejected' err
echo '7 candidate decisions passed (including exact replay and archive tampering)'
export TF_VAR_candidate=$expected
# This module has no providers or backend; use writable local storage for the lock.
mkdir package
cp "$module"/*.tf package/
plan() { terraform -chdir=package plan -no-color -input=false >plan.log 2>&1; }
plan
for path in release-manifest.json console/console.zip lambda/lambda.zip console/artifact-manifest.json lambda/artifact-manifest.json; do
  cp "bundle/$path" backup
  printf tamper >> "bundle/$path"
  if plan; then exit 1; fi
  grep -q 'The release manifest, Lambda or console package is missing' plan.log
  mv backup "bundle/$path"
done
echo '6 provider-free package plans passed'
