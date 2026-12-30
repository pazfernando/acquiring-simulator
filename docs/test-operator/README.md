# TEST recovery · Fernando only

> **Current TEST delivery:** [Foundation and Application](../delivery-groups.md). This supersedes single-state, shared-writer, trigger and teardown instructions below. Historical diagnostics remain context, not activation authority.

These are separate, manual account changes. Neither CI nor Terraform runs these commands. A code review or merge does not authorize them, a new INSTALL, or PROD. Use a private terminal, an independently privileged **Demos2024** session and a coordinated window with no other writers. Never let `github-oidc` grant itself access. Keep all identifiers, policies, errors and evidence private.

## Before any write

Treat the failed APPLY as possible partial installation. Privately check for active writers, the correct TEST backend/key, lock ownership, version history (where enabled), lineage, serial and managed addresses against actual resource ownership and the last successful generation. Check domains individually; a successful call does not prove the target. Stop on a lock, uncertainty, a conflicting name or an existing `module.console.aws_cloudfront_cache_policy.api_disabled` in state pending review. Do not unlock, import, edit state, delete, replace, reuse a plan or retry the job. A partial first install without a successful prior generation can block before planning. Escalate for separate reconciliation; never fabricate or bypass that evidence.

From the reviewed repository root, use Bash, AWS CLI v2 and jq. Enter the expected account from an independent trusted record. Run each block separately in the same shell. Stop on any failure, unexpected identity or concurrent change. The checks cannot make IAM or API Gateway writes conditional atomically.

```bash
set +x
read -rp 'Expected TEST account (12 digits): ' expected
demo() { aws --profile Demos2024 --region us-east-2 --no-cli-pager --output json "$@"; }
check_operator() {
  [[ $expected =~ ^[0-9]{12}$ ]] &&
    demo sts get-caller-identity | jq -e --arg a "$expected" '
      .Account==$a and (.Arn | startswith("arn:aws:sts::"+$a+":assumed-role/github-oidc/") | not)' >/dev/null
}
confirm() {
  local reply
  read -rp "Type $1 to authorize this change: " reply && [[ $reply == "$1" ]]
}
check_operator && demo sts get-caller-identity
```

Verify the displayed operator identity privately. Use only your own authorized session.

## 1. Supplement the existing deployment role

Keep AWS-managed PowerUserAccess intact. Its `Allow` with `NotAction` omits IAM operations from that grant; it is not an explicit deny. The [identity policy](github-oidc-test-supplement.json) adds initial provisioning and readback only for named TEST resources. It does not replace trust, grant policy-version changes or authorize removal. This supplement covers initial installation only. It does not prove that Terraform-reported native teardown succeeded or that the role has teardown permissions; Fernando’s reported native teardown result is separate evidence and is not established by this supplement. Do not update the JSON to grant more permissions without first reconciling effective-policy differences and CloudTrail events, affected resources and conditions, the KMS policy and any pending deletions. Do not invent permissions or change production. No request-tag assumptions were verified. Other policies, boundaries, sessions and organization controls still apply.

**Review the risk before installing:** role creation can choose initial trust, `PutRolePolicy` can write arbitrary inline content (including replacing it), and `CreatePolicy` can supply arbitrary managed policy content. Passing those roles can confer substantial privileges. The runtime guardrail is an attachment, not a permissions boundary. Any principal able to use this shared role may gain the supplement. This is neither proof of isolation nor proof that all provider calls will succeed.

Review the template and existing permissions. The block substitutes `ACCOUNT_ID` in memory, checks the aggregate 10,240-character role inline quota conservatively, refuses a name collision and verifies readback. The compact supplement uses 4,290 characters, leaving 5,950 for existing inline policies. Managed PowerUserAccess is separate. `put-role-policy` is an upsert: keep exclusive control throughout.

```bash
(
  set -euo pipefail
  check_operator
  role=github-oidc
  name=AcqSimTestInitialProvisioning
  doc=$(sed "s/ACCOUNT_ID/$expected/g" docs/test-operator/github-oidc-test-supplement.json | jq -ce 'select(.Version=="2012-10-17" and (.Statement|length)==11)')
  names() { demo iam list-role-policies --role-name "$role" | jq -ce '.PolicyNames | arrays | sort'; }
  before=$(names)
  jq -e --arg n "$name" 'all(.[]; ascii_downcase != ($n|ascii_downcase))' <<<"$before" >/dev/null
  total=${#doc}
  existing=$(jq -r '.[]' <<<"$before")
  while IFS= read -r p; do
    [[ -n $p ]] || continue
    old=$(demo iam get-role-policy --role-name "$role" --policy-name "$p" | jq -ace '.PolicyDocument | objects')
    total=$((total + ${#old}))
  done <<<"$existing"
  (( total <= 10240 ))
  confirm ADD-TEST-INLINE
  check_operator
  now=$(names)
  [[ $now == "$before" ]]
  demo iam put-role-policy --role-name "$role" --policy-name "$name" --policy-document "$doc"
  demo iam get-role-policy --role-name "$role" --policy-name "$name" |
    jq -e --argjson wanted "$doc" '.PolicyDocument==$wanted'
)
```

## 2. Regional API Gateway logging

> For the split deployment use [one-time Foundation setup](../delivery-groups.md#one-time-regional-logging-setup).
> The manual procedure below is historical. Do not run it alongside the workflow.

This account setting is **shared by APIs in us-east-2**, beyond this stack. Coordinate with the regional owner first. An existing service-linked role is not this logging role. Before deployment, verify the regional role is set and readable afterwards; never replace an existing shared role. Inspect privately and re-read the setting after any authorized change:

```bash
check_operator && demo apigateway get-account | jq '{cloudwatchRoleArn}'
```

If already set, stop and have the owner verify the existing role. Only if unset and explicitly authorized, create a **new** dedicated role. `create-role` must succeed; a taken name stops before attachment. The operator needs separate permission to create, attach and pass this role. The second confirmation covers the regional update. If propagation, verification or any step fails, stop and inspect partial changes privately; do not rerun or adopt a leftover role.

```bash
(
  set -euo pipefail
  check_operator
  unset_role() {
    demo apigateway get-account | jq -e '(.throttleSettings|type)=="object" and
      (has("cloudWatchRoleArn")|not) and (.cloudwatchRoleArn==null or .cloudwatchRoleArn=="")' >/dev/null
  }
  unset_role
  role=AcqSimTestApiGatewayLogsOhio
  policy=arn:aws:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs
  trust='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"apigateway.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
  confirm CREATE-LOG-ROLE
  unset_role
  created=$(demo iam create-role --role-name "$role" --assume-role-policy-document "$trust")
  arn="arn:aws:iam::$expected:role/$role"
  id=$(jq -er --arg a "$arn" '.Role | select(.Arn==$a) | .RoleId | strings | select(length>0)' <<<"$created")
  demo iam wait role-exists --role-name "$role"
  same_role() {
    demo iam get-role --role-name "$role" |
      jq -e --arg id "$id" --arg a "$arn" '.Role.RoleId==$id and .Role.Arn==$a' >/dev/null
  }
  same_role
  demo iam attach-role-policy --role-name "$role" --policy-arn "$policy"
  demo iam list-attached-role-policies --role-name "$role" |
    jq -e --arg p "$policy" '[.AttachedPolicies[].PolicyArn]==[$p]'
  confirm SET-OHIO-LOG-ROLE
  check_operator
  same_role
  unset_role
  demo apigateway update-account --patch-operations "op=replace,path=/cloudwatchRoleArn,value=$arn" >/dev/null
  demo apigateway get-account | jq -e --arg a "$arn" '.cloudwatchRoleArn==$a'
)
```

## 3. JWT authorizer and HTTP API failures

A failure to create the JWT authorizer during APPLY is different from a `401` or `403` at first access. Do not infer the cause from either symptom. For first-access rejection, diagnose Keycloak availability, discovery/JWKS reachability and contents, issuer, the `acq-test-console` audience, the `console-demo` client and the `console.demo` scope before proposing any change. Use an authenticated access check that performs no purchase and never records tokens in logs. Do not assume a cause or that Keycloak is available after teardown.

After reconciliation, follow the [TEST installation procedure](../test-installation.md) with fresh validation, approval and a fresh locked plan. The commands above do not establish deployment readiness.
