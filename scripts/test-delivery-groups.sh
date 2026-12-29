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
