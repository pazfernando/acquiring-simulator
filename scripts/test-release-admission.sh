#!/usr/bin/env bash
# Run the release composite against a simulated API, then test both package manifests. No real API, tokens or AWS.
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
PYTHONPATH=scripts python3 -m unittest test_native_delivery.NativeDelivery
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
expected=41:73:$(sha256sum bundle/release-manifest.json|cut -d' ' -f1)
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
