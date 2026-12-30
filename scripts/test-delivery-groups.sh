#!/usr/bin/env bash
# No AWS credentials, backend, providers, source mutation or remote operations.
set -euo pipefail
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
scope() {
  local expected=$1
  shift
  actual=$(printf '%s\0' "$@" | bash scripts/delivery-scope.sh paths)
  [[ $actual == "$expected" ]] || { echo "Wrong scope: $* ($actual)" >&2; exit 1; }
}
app=$'foundation=false\napplication=true'
infra=$'foundation=true\napplication=false'
both=$'foundation=true\napplication=true'
scope "$app" console-ui/js/app.js
scope "$app" transaction-engine/src/main/java/Processor.java
scope "$app" infra/terraform-stack/modules/api/main.tf
scope "$infra" infra/terraform-stack/envs/foundation/main.tf
scope "$infra" infra/terraform/modules/keycloak/versions.tf
scope "$both" infra/terraform-stack/modules/target/main.tf
scope "$both" infra/terraform/test-diagnostic/supply.json
scope "$both" infra/terraform-stack/modules/console/main.tf console-ui/index.html
scope $'foundation=false\napplication=false' docs/aws-operation-a.md README.md
echo '9 change ranges passed'
export TARGET=test OPERATION=INSTALL AWS_REGION=us-east-2 AWS_ACCOUNT_ID=650251690024
export DNS_ZONE_ID=Z04859459S1V8RXNLR90 BASE_DOMAIN=test.acq-sim.cloudio.click
export TF_VAR_foundation_sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
source scripts/stack-checks.sh
jq -n --arg bucket "$bucket" --arg prefix "$prefix" '
  (["journal","events","issuer_truth","registry","connections","assertion_replay"] |
    map({key:.,value:($prefix+gsub("_";"-"))})|from_entries) as $tables |
  {version:1,digest:env.TF_VAR_foundation_sha256,region:env.AWS_REGION,account:env.AWS_ACCOUNT_ID,
   zone:env.DNS_ZONE_ID,issuer:("https://auth."+env.BASE_DOMAIN+"/realms/acq-test"),bucket:$bucket,
   certificate:"arn:aws:acm:us-east-2:650251690024:certificate/mock",
   viewer:"arn:aws:acm:us-east-1:650251690024:certificate/mock",
   guardrail:"arn:aws:iam::650251690024:policy/acq-sim-test-runtime-guardrail",
   task:"task",ready:"ok",distribution:"cf",
   data:{table_names:$tables,table_arns:($tables|map_values("arn:aws:dynamodb:us-east-2:650251690024:table/"+.))}}' > "$tmp/valid"
validate_contract "$tmp/valid" >/dev/null
for mutation in 'null' '.version=2' '.digest="stale"' '.zone=""' '.region="us-east-1"' '.bucket="other"' 'del(.data)' '.data.table_arns.events="unexpected"' 'del(.ready)'; do
  jq "$mutation" "$tmp/valid" > "$tmp/bad"
  if validate_contract "$tmp/bad" >/dev/null 2>&1; then echo "accepted $mutation"; exit 1; fi
done
echo '10 contract cases passed'
for group in foundation application; do
  export TF_VAR_delivery_group=$group TF_VAR_state_region=us-east-1
  export TF_VAR_environment=test TF_VAR_aws_region=$AWS_REGION TF_VAR_aws_account_id=$AWS_ACCOUNT_ID
  export TF_VAR_base_domain=$BASE_DOMAIN TF_VAR_dns_zone_id=$DNS_ZONE_ID
  export TF_VAR_state_bucket_arn=arn:aws:s3:::acq-sim-tfstate-650251690024-us-east-1-an
  export TF_VAR_aws_role_arn=arn:aws:iam::650251690024:role/github-oidc-$group
  export TF_VAR_state_key=env/test/$group/terraform.tfstate
  terraform -chdir=infra/terraform-stack/modules/target plan -input=false -no-color > "$tmp/out"
done
if TF_VAR_state_key=env/test/terraform.tfstate terraform -chdir=infra/terraform-stack/modules/target plan -input=false -no-color > "$tmp/out" 2>&1; then exit 1; fi
grep -q 'scoped TEST key' "$tmp/out"
echo '2 target plans and legacy key rejection passed'
# The loop above ends on Application. Reject the Foundation key or role in
# isolation, including differences Actions expressions compare case-insensitively.
for bad in TF_VAR_state_region=US-EAST-1 TF_VAR_state_key=env/test/foundation/terraform.tfstate TF_VAR_aws_region=us-east-1 \
    TF_VAR_aws_role_arn=arn:aws:iam::650251690024:role/github-oidc-foundation TF_VAR_dns_zone_id=ZOTHER \
    TF_VAR_aws_role_arn=arn:aws:iam::650251690024:role/github-oidc-Application; do
  if env "$bad" terraform -chdir=infra/terraform-stack/modules/target plan -input=false -no-color > "$tmp/out" 2>&1; then exit 1; fi
  grep -Eq 'Wrong TEST account|Expected us-east-2' "$tmp/out"
done
if TF_VAR_state_key=env/test/foundation/terraform.tfstate \
    TF_VAR_aws_role_arn=arn:aws:iam::650251690024:role/github-oidc-foundation \
    terraform -chdir=infra/terraform-stack/modules/target plan -input=false -no-color > "$tmp/out" 2>&1; then exit 1; fi
grep -q 'Wrong TEST account' "$tmp/out"
echo '7 wrong-target plans rejected'
# Real provider-free diagnostic. No plans or logs from a deployed root.
check_reason() {
  local expected=$1
  TF_VAR_initialization_log="$tmp/failure" terraform -chdir=infra/terraform-stack/modules/target plan \
    -input=false -no-color > "$tmp/diagnostic" 2>&1
  grep -Eq "initialization_cause += \"$expected\"" "$tmp/diagnostic"
  if grep -q PRIVATE "$tmp/diagnostic"; then echo 'Unredacted diagnostic'; exit 1; fi
}
printf 'PRIVATE AccessDenied' > "$tmp/failure"
check_reason 'access denied'
printf 'PRIVATE Failed to install provider' > "$tmp/failure"
check_reason 'provider installation failed'
printf 'PRIVATE Error acquiring the state lock' > "$tmp/failure"
check_reason 'state lock acquisition failed'
printf 'no space left on device PRIVATE' > "$tmp/failure"
check_reason 'storage exhausted'
for reason in 'PRIVATE unknown' 'PRIVATE Access Denied: Failed to install provider' ''; do
  printf '%s' "$reason" > "$tmp/failure"
  check_reason 'cause undetermined'
done
printf '%65536s' 'PRIVATE AccessDenied' > "$tmp/failure"
check_reason 'access denied'
printf x >> "$tmp/failure"
check_reason 'cause undetermined'
rm "$tmp/failure"
check_reason 'cause undetermined'
echo '10 bounded initialization diagnostics passed'
# Provider-free fixture: use the real scope and input validation. Only
# relocate the JSON policy into a subdirectory so Terraform reads it as
# data, not as overrides of cloud resources absent from this scratch root.
check_guard() {
  local expected=$1 confirmation=$2
  if terraform -chdir="$gate" plan -input=false -no-color \
      -var="teardown_confirmation=$confirmation" > "$gate/result" 2>&1; then
    [[ $expected == allow ]]
  else
    [[ $expected == deny ]]
    grep -Fq "Expected the reviewed $group lifecycle protections" "$gate/result"
  fi
}
for group in foundation application; do
  if [[ $group == foundation ]]; then root=foundation; other=application; else root=stack; other=foundation; fi
  source_root=infra/terraform-stack/envs/$root
  gate="$tmp/gate-$group"
  mkdir -p "$gate/guards"
  cp "$source_root/protection_override.tf" "$gate/"
  awk '/^# Default to an invalid policy/{active=1} active' "$source_root/variables.tf" |
    sed 's|/protection_override.tf.json|/guards/protection_override.tf.json|' > "$gate/main.tf"
  policy="$gate/guards/protection_override.tf.json"
  consent="DELETE test $group ALL DATA NO NEW BACKUPS"
  cp "$source_root/protection_override.tf.json" "$policy"
  check_guard allow ""
  check_guard deny "$consent"
  sed 's/"prevent_destroy": true/"prevent_destroy": false/g' "$source_root/protection_override.tf.json" > "$policy"
  check_guard deny ""
  check_guard deny "$consent"
  rm "$policy"
  check_guard deny ""
  check_guard deny "DELETE test $other ALL DATA NO NEW BACKUPS"
  check_guard allow "$consent"
  rm "$gate/protection_override.tf"
  check_guard deny "$consent"
done
echo '16 lifecycle selection plans passed'
# Synthetic AWS CLI receipts only; no AWS calls, backend or providers.
mkdir "$tmp/proof"
proof=$tmp/proof
cat > "$proof/caller.json" <<'JSON'
{"Account":"650251690024","Arn":"arn:aws:sts::650251690024:assumed-role/github-oidc-application/terraform-test-plan"}
JSON
jq -n '{id:("/hostedzone/"+env.DNS_ZONE_ID),name:(env.BASE_DOMAIN+"."),private:false}' > "$proof/zone.json"
echo '{"cloudwatchRoleArn":"arn:aws:iam::650251690024:role/demo-logs"}' > "$proof/gateway.json"
echo '{"LocationConstraint":null}' > "$proof/location.json"
jq -n '{id:("a"*64)}' > "$proof/owner.json"
cp "$proof/owner.json" "$proof/acl.json"
echo '{"ServerSideEncryptionConfiguration":{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}}' > "$proof/enc.json"
echo '{"PublicAccessBlockConfiguration":{"BlockPublicAcls":true,"IgnorePublicAcls":true,"BlockPublicPolicy":true,"RestrictPublicBuckets":true}}' > "$proof/pab.json"
echo '{"OwnershipControls":{"Rules":[{"ObjectOwnership":"BucketOwnerEnforced"}]}}' > "$proof/own.json"
echo '{"ContentLength":42,"ServerSideEncryption":"AES256"}' > "$proof/head.json"
verify_receipts() {
  terraform -chdir=infra/terraform-stack/modules/target plan -input=false -no-color \
    -var="caller_file=$proof/caller.json" -var="backend_receipts=$proof" > "$tmp/proof.log" 2>&1
}
verify_receipts
for change in 'zone:.private=true' 'zone:.name="other.example."' 'zone:.id="/hostedzone/ZOTHER"' 'zone:del(.private)' \
    'caller:.Arn="other"' 'gateway:del(.cloudwatchRoleArn)' 'location:{}' 'acl:.id="other"' \
    'enc:.ServerSideEncryptionConfiguration.Rules=[]' 'pab:.PublicAccessBlockConfiguration.BlockPublicPolicy=false' \
    'own:.OwnershipControls.Rules=[]' 'head:.ContentLength=0' 'head:.DeleteMarker=true' 'head:.ServerSideEncryption=null'; do
  file="$proof/${change%%:*}.json"
  cp "$file" "$tmp/clean"
  jq "${change#*:}" "$tmp/clean" > "$file"
  if verify_receipts; then echo "Accepted invalid receipt: $change"; exit 1; fi
  grep -q 'Module output value precondition failed' "$tmp/proof.log"
  mv "$tmp/clean" "$file"
done
# Foundation initially verifies the caller and regional prerequisite before storage reads.
foundation_gate() {
  TF_VAR_delivery_group=foundation TF_VAR_state_key=env/test/foundation/terraform.tfstate \
    TF_VAR_aws_role_arn=arn:aws:iam::650251690024:role/github-oidc-foundation \
    terraform -chdir=infra/terraform-stack/modules/target plan -input=false -no-color \
      -var="caller_file=$proof/caller.json" "$@" > "$tmp/proof.log" 2>&1
}
gate_arg="-var=gateway_file=$proof/gateway.json"
if foundation_gate "$gate_arg"; then exit 1; fi
grep -q 'Unexpected STS account' "$tmp/proof.log"
sed -i 's/github-oidc-application/github-oidc-foundation/' "$proof/caller.json"
foundation_gate "$gate_arg"
if foundation_gate; then exit 1; fi
grep -q 'Missing or invalid regional' "$tmp/proof.log"
for bad in '{}' '{"cloudwatchRoleArn":null}' '{"cloudwatchRoleArn":"arn:aws:iam::000000000000:role/logs"}' 'invalid'; do
  echo "$bad" > "$proof/gateway.json"
  if foundation_gate "$gate_arg"; then exit 1; fi
  grep -q 'Missing or invalid regional' "$tmp/proof.log"
done
echo '7 Foundation identity and logging plans passed'
echo '22 isolated AWS receipt cases passed'
# No canonical account listing or Application state reads for Foundation.
rm "$proof/owner.json" "$proof/acl.json"
echo '{"cloudwatchRoleArn":"arn:aws:iam::650251690024:role/demo-logs"}' > "$proof/gateway.json"
echo '{"Status":"Enabled"}' > "$proof/versioning.json"
foundation_gate "-var=backend_receipts=$proof"
for change in 'versioning:{}' 'versioning:.Status="Suspended"' 'own:.OwnershipControls.Rules+=.OwnershipControls.Rules' \
    'head:.DeleteMarker=null' 'head:.ServerSideEncryption="other"' 'zone:.private=true' 'head:.ContentLength=0' \
    'pab:.PublicAccessBlockConfiguration.RestrictPublicBuckets=false' 'location:.LocationConstraint="us-east-2"'; do
  file="$proof/${change%%:*}.json"
  cp "$file" "$tmp/clean"
  jq "${change#*:}" "$tmp/clean" > "$file"
  if foundation_gate "-var=backend_receipts=$proof"; then echo "Accepted invalid Foundation receipt: $change"; exit 1; fi
  grep -Eq 'Expected private, owner-enforced|Expected the public TEST hosted zone' "$tmp/proof.log"
  mv "$tmp/clean" "$file"
done
echo '10 Foundation storage plans passed'
# The shared backend contract requires exactly one SSE-S3 default and an
# independently verified AES256 state object. Never infer one from the other.
for change in 'enc:.ServerSideEncryptionConfiguration.Rules[0].ApplyServerSideEncryptionByDefault.SSEAlgorithm="aws:kms"' \
    'enc:.ServerSideEncryptionConfiguration.Rules+=.ServerSideEncryptionConfiguration.Rules' \
    'head:.ServerSideEncryption="aws:kms"' 'head:del(.ServerSideEncryption)'; do
  file="$proof/${change%%:*}.json"
  cp "$file" "$tmp/clean"
  jq "${change#*:}" "$tmp/clean" > "$file"
  if foundation_gate "-var=backend_receipts=$proof"; then echo "Accepted non-SSE-S3 receipt: $change"; exit 1; fi
  grep -q 'Expected private, owner-enforced SSE-S3' "$tmp/proof.log"
  mv "$tmp/clean" "$file"
done
echo '4 SSE-S3 negative plans passed'
python3 - <<'PY'
from pathlib import Path
import re
base=Path("infra/terraform-stack")
def source(d):
    return "\n".join(f.read_text() for f in d.glob("*.tf"))

def inventory(root):
    text=source(base/"envs"/root)
    assert "use_lockfile = true" in text and "encrypt      = true" in text
    assert "terraform_remote_state" not in text
    group="application" if root=="stack" else "foundation"
    assert f'env/test/{group}/terraform.tfstate' in text
    assert f'github-oidc-{group}' in text
    assert not set(re.findall(r'var\.(\w+)',text))-set(re.findall(r'variable "(\w+)"',text))
    def managed(body,prefix=""):
        return {prefix+t+"."+n for t,n in re.findall(r'(?m)^resource "(\w+)" "(\w+)"',body)}
    result=managed(text)
    for name,body in re.findall(r'(?ms)^module "(\w+)" {(.*?)^}',text):
        path=re.search(r'source\s*=\s*"([^"]+)"',body)[1]
        module=source(base/"envs"/root/path)
        assert module and not re.search(r'(?m)^module "',module), "update dependency graph for "+name
        args=set(re.findall(r'(?m)^  (\w+) +=',body))-{'source','providers','depends_on'}
        variables=dict(re.findall(r'(?ms)^variable "(\w+)" {(.*?)(?=^\w+ "|\Z)',module))
        required={k for k,v in variables.items() if not re.search(r'(?m)^  default +=',v)}
        assert required<=args<=variables.keys(),name
        assert set(re.findall(r'module\.'+name+r'\.(\w+)',text))<=set(re.findall(r'output "(\w+)"',module)),name
        result |= managed(module,"module."+name+".")
    return result
# Normal checkout must independently pin exactly the original eight guards.
import json
for root,group,expected in [
    ("foundation","foundation",{"aws_acm_certificate.test","aws_acm_certificate.viewer",
      "aws_route53_record.validation","aws_ssm_parameter.origin","aws_ssm_parameter.contract"}),
    ("stack","application",{"aws_s3_object.console_asset","aws_s3_object.console_index","aws_kms_key.issuer"}),
]:
    folder=base/"envs"/root
    policy=folder/"protection_override.tf.json"
    wanted={}
    for address in expected:
        kind,name=address.split(".")
        wanted.setdefault(kind,{})[name]={"lifecycle":{"prevent_destroy":True}}
    assert json.loads(policy.read_text())=={"resource":wanted}
    scope=(folder/"protection_override.tf").read_text()
    labels=re.findall(r'(?m)^    (aws_\w+) += (\[.+\])$',scope)
    assert {t+"."+name for t,names in labels for name in json.loads(names)}==expected
    definitions="\n".join(p.read_text() for p in folder.glob("*.tf") if not p.name.endswith("_override.tf"))
    assert all(definitions.count(f'resource "{t}" "{name}"')==1 for t,names in wanted.items() for name in names)
    assert "jsondecode(file(local.protection_file)) == local.protection_policy" in definitions
    assert "!fileexists(local.protection_file)" in definitions
    assert f"DELETE test {group} ALL DATA NO NEW BACKUPS" in definitions
print("8 pinned lifecycle guards passed")
f=inventory('foundation')
a=inventory('stack')
assert not a&f
import json
for group,root,expected in [('foundation','foundation',f),('application','stack',a)]:
    assert json.loads((base/'envs'/root/'ownership.json').read_text())=={group:sorted(expected)}, group
assert 'module.console.aws_s3_object.config' in a and 'module.console.aws_s3_bucket.console' in f
assert 'aws_ssm_parameter.contract' in f and 'terraform_data.keycloak_oidc_ready' in f
assert not any(re.search(r'aws_(db_|dynamodb_table|ecs_|s3_bucket|cloudfront|acm_|vpc|ssm_parameter)',x) for x in a)
assert not any(re.search(r'aws_(lambda_|apigateway|api_gateway|s3_object)',x) for x in f)
assert not re.search('var.candidate|/bundle/|module.lambda_package',source(base/'envs/foundation'))
print('Disjoint resource declarations:',len(f),'Foundation,',len(a),'Application')
workflows=Path('.github/workflows')
foundation=(workflows/'deploy-foundation.yml').read_text()
product=(workflows/'deploy-product.yml').read_text()
writer=(workflows/'terraform.yml').read_text()
for w in [foundation,writer]:
    assert 'environment: test' in w and 'id-token: write' in w and 'stack-authority.sh' in w
    assert ' -target' not in w
assert 'workflow_dispatch:' in foundation and 'workflow_run:' not in foundation and 'ARTIFACT_ID' not in foundation
assert 'deploy-foundation.yml' not in product+writer and 'envs/foundation' not in writer
assert 'workflow_run:' in product and 'workflow_dispatch:' in product and 'Application changed' in product
assert writer.index('foundation_ready')<writer.index('          capture')<writer.index('          apply_checked')<writer.index('          verify_install')
assert 'MANIFEST_SHA256' in writer and 'ARCHIVE_SHA256' in writer
assert (workflows/'teardown.yml').read_text().count('require_empty_application')==2
print('Workflow and ownership invariants passed')
# Run the current guard scripts, not the retired route/writer/result graph.
import json, subprocess, tempfile, textwrap
def shell(workflow, step):
    block=workflow.split("name: "+step+"\n")
    assert len(block)==2,step
    body=block[1].split("        run: |\n",1)[1]
    return textwrap.dedent(re.split(r"(?m)^(?= {0,9}\S)",body,1)[0])

def guard(script, env, **invalid):
    result=subprocess.run(["bash","-eo","pipefail","-c",script],env=env,capture_output=True)
    assert result.returncode==0,result.stderr
    for key,value in invalid.items():
        result=subprocess.run(["bash","-eo","pipefail","-c",script],env={**env,key:value},capture_output=True)
        assert result.returncode==1 and b"admission rejected:" in result.stderr,key
    return 1+len(invalid)

sha="1"*40
repo="pazfernando/acquiring-simulator"
ref=repo+"/.github/workflows/deploy-product.yml@refs/heads/main"
candidate="2:3:"+"a"*64
entry=shell(product,"Require successful protected main CI push completion")
caller=shell(writer,"Require the validated delivery caller and target")
n=guard(entry,dict(TRUSTED="true",WORKFLOW_REF=ref,EVENT_NAME="workflow_run",
        SOURCE_EVENT="push",SOURCE_BRANCH="main",SOURCE_STATUS="completed",SOURCE_CONCLUSION="success",
        SOURCE_PATH=".github/workflows/ci.yml",SOURCE_REPO="1464183820",SOURCE_HEAD_REPO="1464183820",
        SOURCE_RUN="2",SOURCE_ATTEMPT="1",SOURCE_SHA=sha),
        TRUSTED="false",SOURCE_CONCLUSION="failure",SOURCE_EVENT="pull_request",SOURCE_HEAD_REPO="1",
        SOURCE_PATH=".github/workflows/deploy-foundation.yml",SOURCE_BRANCH="other",SOURCE_ATTEMPT="0")
n+=guard(entry,dict(TRUSTED="true",WORKFLOW_REF=ref,EVENT_NAME="workflow_dispatch"),TRUSTED="false")
with tempfile.TemporaryDirectory() as tmp:
    event=Path(tmp)/"event"
    for name,payload in [("workflow_run",{"workflow_run":{"head_sha":sha,"id":2,"run_attempt":1}}),
                         ("workflow_dispatch",{"inputs":{"ci_run":"2","ci_attempt":"1"}})]:
        event.write_text(json.dumps(payload))
        n+=guard(caller,dict(GITHUB_REPOSITORY=repo,GITHUB_REPOSITORY_ID="1464183820",
            GITHUB_REPOSITORY_OWNER_ID="819418",TARGET="test",CANDIDATE=candidate,CANDIDATE_SHA=sha,
            GITHUB_EVENT_NAME=name,GITHUB_EVENT_PATH=str(event),GITHUB_RUN_ATTEMPT="1",GITHUB_SHA=sha,
            GITHUB_REF="refs/heads/main",GITHUB_REF_PROTECTED="true",GITHUB_WORKFLOW_REF=ref,TAG="",TAG_OBJECT=""),
            TARGET="prod",GITHUB_SHA="2"*40,GITHUB_RUN_ATTEMPT="2",GITHUB_REF_PROTECTED="false",
            CANDIDATE="9:3:"+"a"*64,GITHUB_WORKFLOW_REF=ref.replace("deploy-product","deploy-foundation"))
# Do not reimplement expression evaluation. Assert every binding and run
# the provider-free module with wrong target values above.
plan = writer.split("\n  plan:\n", 1)[1]
teardown = (workflows / "teardown.yml").read_text()
for key in ("AWS_ACCOUNT_ID", "AWS_ROLE_ARN", "AWS_REGION", "BASE_DOMAIN",
            "DNS_ZONE_ID", "TF_STATE_BUCKET", "TF_STATE_REGION", "TF_STATE_KEY"):
    expression = "${{ vars.TEST_" + key + " }}"
    assert plan.count("      " + key + ": " + expression + "\n") == 1, key
    name = {"TF_STATE_REGION": "state_region", "TF_STATE_BUCKET": "state_bucket_arn", "TF_STATE_KEY": "state_key"}.get(key, key.lower())
    prefix = "arn:aws:s3:::" if key == "TF_STATE_BUCKET" else ""
    assert plan.count("      TF_VAR_" + name + ": " + prefix + expression + "\n") == 1, name
    foundation_key = "FOUNDATION_" + key if key in {"AWS_ROLE_ARN", "TF_STATE_KEY"} else key
    binding = "${{ vars.TEST_" + foundation_key + " }}"
    assert foundation.count("      TF_VAR_" + name + ": " + prefix + binding + "\n") == 1, name
    target = next(line.split(": ", 1)[1] for line in teardown.splitlines() if line.startswith("  " + key + ": "))
    assert teardown.count("      TF_VAR_" + name + ": " + prefix + target + "\n") == 1, name
assert "TF_VAR_delivery_dir: ${{ runner.temp }}/direct-bundle" in teardown
assert "TF_VAR_delivery_dir" not in foundation
assert "ln -s" not in teardown+writer
assert 'bundle    = local.release_bundle' in source(base/"envs/stack")
assert 'release_bundle = "${var.delivery_dir}/bundle"' in source(base/"envs/stack")
assert "TF_VAR_teardown_confirmation: ${{ inputs.confirmation }}" in teardown
assert "TF_VAR_teardown_confirmation" not in foundation+writer
assert "sparse-checkout" not in foundation+writer
assert "sed -" not in teardown and "prevent_destroy" not in teardown
assert "TF_VAR_environment: ${{ inputs.target }}" in teardown
assert "TF_VAR_delivery_group: ${{ inputs.group }}" in teardown
assert teardown.index("Validate teardown group") < teardown.index("aws-actions/configure-aws-credentials@")
assert "export TF_VAR_environment=" not in teardown
assert plan.index("aws route53 get-hosted-zone") < plan.index("-var=\"backend_receipts=") < plan.index("terraform init -input=false -lockfile=readonly")
assert "review-backend.tfbackend" not in plan
assert "TF_VAR_environment: test" in foundation
assert "TF_VAR_delivery_group: foundation" in foundation
assert foundation.index("Validate Foundation settings") < foundation.index("aws-actions/configure-aws-credentials@")
assert "TF_VAR_delivery_group: application" in plan
assert "TF_VAR_candidate: ${{ inputs.candidate }}" in plan
assert "TF_VAR_environment: ${{ inputs.target }}" in plan
assert plan.index("Validate target settings") < plan.index("aws-actions/configure-aws-credentials@")
assert "TF_VAR_state_key=%s" not in writer
assert "continue-on-error:" not in product+writer
assert "needs: candidate\n    if: needs.candidate.outputs.candidate != ''" in product
assert "uses: ./.github/workflows/terraform.yml\n    with:\n      target: test" in product
assert writer.index("    needs: static")<writer.index("    needs: admission")<writer.index("          verify_install")
assert writer.index("          verify_install")<writer.index("Remove private bundle")<writer.index("Report technical success")
assert "if:" not in writer.split("Report technical success",1)[1]
print(f"{n} protected caller cases and declarative metadata bindings passed")
PY
export GITHUB_WORKSPACE=$PWD
work=$tmp
terraform() {
  [[ $1 == show && $2 == -json ]]
  cat "$work/review.tfplan"
}
fixture() {
  export DELIVERY_GROUP=$1 OPERATION=$2
  jq -n --arg a "$3" --argjson ops "$4" '{resource_changes:[{mode:"managed",address:$a,change:{actions:$ops}}]}' > "$work/review.tfplan"
  owned_plan >/dev/null
}
f=module.console.aws_s3_bucket.console
a='aws_s3_object.console_asset["index.html"]'
fixture foundation FOUNDATION "$f" '["create"]'
fixture application INSTALL "$a" '["update"]'
fixture application TEARDOWN "$a" '["delete"]'
if fixture foundation FOUNDATION "$a" '["create"]' ||
   fixture application INSTALL "$f" '["update"]' ||
   fixture application INSTALL "$a" '["delete","create"]' ||
   fixture application TEARDOWN "$f" '["delete"]' ||
   fixture application INSTALL "$a" '["delete"]'; then exit 1; fi
echo '8 saved-plan boundary cases passed'
