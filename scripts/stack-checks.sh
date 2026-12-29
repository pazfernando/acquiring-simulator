# Sourced only inside a private, fail-fast step with stdout/stderr withheld.
prefix="acq-sim-$TARGET-"
bucket="${prefix}console-$AWS_ACCOUNT_ID-$AWS_REGION"
remove=false
[[ $OPERATION != TEARDOWN ]] || remove=true
hash() { sha256sum -- "$1" | cut -d' ' -f1; }
# Single-object target and backend reads; preserve INSTALL output verbatim.
stack_read() {
  if [[ $remove == true ]]; then
    aws "$@" | jq -es 'select(length==1)|.[0]|select(type=="object" and (has("Error") or has("Errors")|not))'
  else
    aws "$@"
  fi
}
state_api() {
  local action=$1
  shift
  stack_read s3api "$action" --region "$TF_STATE_REGION" --expected-bucket-owner "$AWS_ACCOUNT_ID" --bucket "$TF_STATE_BUCKET" "$@"
}
test_install() { [[ $TARGET == test && $OPERATION == INSTALL ]]; }

# A null version is not a historical receipt. Bind this read to HEAD and
# corroborate the current object against the CLI's complete paginated list.
read_unversioned() {
  local base="$work/$1" etag digest
  state_api head-object --key "$TF_STATE_KEY" > "$base.head"
  etag=$(jq -esr 'select(length==1)|.[0].ETag|strings|select(test("^\"[^\"[:cntrl:]]+\"\\z"))' "$base.head")
  state_api get-object --key "$TF_STATE_KEY" --if-match "$etag" "$base.raw" > "$base.get"
  digest=$(hash "$base.raw")
  jq -esS --slurpfile head "$base.head" --arg sha "$digest" --argjson size "$(wc -c < "$base.raw")" '
    def verified: (.VersionId==null or .VersionId=="null") and
      (.ServerSideEncryption|IN("AES256","aws:kms")) and
      ((has("DeleteMarker")|not) or .DeleteMarker==false) and (has("Error")|not) and
      .ContentLength==$size and $size>0;
    select(length==1)|.[0]|select(verified and ($head[0]|verified) and
      .ETag==$head[0].ETag and .ServerSideEncryption==$head[0].ServerSideEncryption) |
    .VersionId="null" | .sha256=$sha' "$base.get" > "$base.meta"
  install_history "$1" Unversioned
}
install_history() {
  local base="$work/$1"
  state_api list-object-versions --prefix "$TF_STATE_KEY" > "$base.history"
  jq -es --arg mode "$2" --slurpfile m "$base.meta" --argjson size "$(wc -c < "$base.raw")" '
    def id: type=="string" and test("^[^[:space:][:cntrl:]]+\\z");
    def tag: type=="string" and test("^\"[^\"[:cntrl:]]+\"\\z");
    def row: (has("Error")|not) and (.Key|startswith(env.TF_STATE_KEY)) and
      (.VersionId|id) and (.IsLatest|type=="boolean");
    env.TF_STATE_KEY as $k | ($k+".tflock") as $lock |
    select(length==1)|.[0] | (has("Error")|not) and
    ((has("IsTruncated")|not) or .IsTruncated==false) and .NextToken==null and
    .NextKeyMarker==null and .NextVersionIdMarker==null and
    ((has("Prefix")|not) or .Prefix==$k) and ((has("Name")|not) or .Name==env.TF_STATE_BUCKET) and
    ((has("CommonPrefixes")|not) or .CommonPrefixes==[]) and
    (.Versions|type=="array") and
    ((has("DeleteMarkers")|not) or (.DeleteMarkers|type=="array")) and
    all(.DeleteMarkers[]?; row and .Key!=$k and $mode=="Enabled") and
    all(.Versions[]; row and (.ETag|tag) and (.Size|type=="number" and .>=0 and .==floor) and
      (if $mode=="Unversioned" then .VersionId=="null" and .IsLatest and .Key!=$lock
       else .Key!=$lock or .IsLatest==false end)) and
    ((.Versions + .DeleteMarkers) | group_by(.Key) |
      all(.[]; length==(unique_by(.VersionId)|length) and (map(select(.IsLatest))|length==1))) and
    ($m|length==1) and ($m[0]|(has("Error")|not) and
      ((has("DeleteMarker")|not) or .DeleteMarker==false) and .ContentLength==$size and $size>0) and
    ([.Versions[]|select(.Key==$k)] | .[0] |
      .IsLatest==true and .VersionId==$m[0].VersionId and .ETag==$m[0].ETag and .Size==$size)' "$base.history"

  # Only exact state versions are immutable evidence. PLAN and APPLY churn locks.
  if [[ $2 == Enabled ]]; then
    jq '[.Versions[]|select(.Key==env.TF_STATE_KEY)|{VersionId,ETag,Size}]' "$base.history" > "$base.state-versions"
    if [[ $1 == current ]]; then
      cmp "$work/before.state-versions" "$base.state-versions"
    elif [[ $1 == after ]]; then
      jq -e --slurpfile old "$work/before.state-versions" '($old[0] - .)==[]' "$base.state-versions"
    fi
  fi
}
verify_target() {
  local failure='Target identity or zone verification failed.'
  stack_read sts get-caller-identity | jq -e '
    .Account==env.AWS_ACCOUNT_ID and .Arn==("arn:aws:sts::"+.Account+":assumed-role/"+(env.AWS_ROLE_ARN|split("/")|last)+"/terraform-"+env.TARGET+"-plan")'
  stack_read route53 get-hosted-zone --id "$DNS_ZONE_ID" | jq -e '
    .HostedZone | .Id==("/hostedzone/"+env.DNS_ZONE_ID) and .Config.PrivateZone==false
      and (.Name|ascii_downcase|rtrimstr("."))==env.BASE_DOMAIN'
  failure='S3 state or backend verification failed.'
  state_api get-bucket-location | jq -e 'has("LocationConstraint") and (.LocationConstraint//"us-east-1")==env.TF_STATE_REGION'
  state_api get-bucket-encryption | jq -e '.ServerSideEncryptionConfiguration.Rules[0].ApplyServerSideEncryptionByDefault.SSEAlgorithm|IN("AES256","aws:kms")'
  state_api get-bucket-ownership-controls | jq -e '.OwnershipControls.Rules==[{ObjectOwnership:"BucketOwnerEnforced"}]'
  if [[ $remove == true ]]; then
    state_api get-public-access-block | jq -e '.PublicAccessBlockConfiguration |
      all(.BlockPublicAcls,.IgnorePublicAcls,.BlockPublicPolicy,.RestrictPublicBuckets; .==true)'
    state_api head-object --key "$TF_STATE_KEY" | jq -e '(.ContentLength|type=="number" and .>0)
      and .DeleteMarker!=true and (.ServerSideEncryption|IN("AES256","aws:kms"))'
  fi
}
snapshot() {
  local out=$1 mode=Enabled failure='S3 state or backend verification failed.'
  verify_target
  if test_install; then
    state_api get-bucket-versioning > "$work/$out.versioning"
    if [[ ! -s $work/$out.versioning ]]; then
      mode=Unversioned
    else
      mode=$(jq -esr 'select(length==1)|.[0]|
        if .=={} then "Unversioned"
        elif .Status=="Enabled" and (del(.Status,.MFADelete)=={}) and
          ((has("MFADelete")|not) or (.MFADelete|IN("Enabled","Disabled"))) then "Enabled"
        else empty end' "$work/$out.versioning")
    fi
    echo "$mode" > "$work/$out.mode"
    if [[ $out != before ]]; then cmp "$work/before.mode" "$work/$out.mode"; fi
  else
    state_api get-bucket-versioning | jq -e '.Status=="Enabled"'
  fi
  state_api get-public-access-block | jq -e '.PublicAccessBlockConfiguration |
    .BlockPublicAcls and .IgnorePublicAcls and .BlockPublicPolicy and .RestrictPublicBuckets'
  if [[ $mode == Unversioned ]]; then
    read_unversioned "$out"
  else
    state_api get-object --key "$TF_STATE_KEY" "$work/$out.raw" > "$work/$out.meta"
    jq -e '(.VersionId|type=="string" and length>0 and .!="null") and
      (.ServerSideEncryption|IN("AES256","aws:kms")) and .DeleteMarker!=true' "$work/$out.meta"
    if test_install; then
      install_history "$out" Enabled
    else
      state_api list-object-versions --prefix "$TF_STATE_KEY" > "$work/$out.history"
      jq -e --slurpfile m "$work/$out.meta" '
        all(.Versions[]; .Key!=(env.TF_STATE_KEY+".tflock") or .IsLatest!=true) and
        all(.DeleteMarkers[]?; .Key!=env.TF_STATE_KEY) and
        ([.Versions[]|select(.Key==env.TF_STATE_KEY and .IsLatest)]|length==1 and .[0].VersionId==$m[0].VersionId)' "$work/$out.history"
    fi
  fi
  failure='State or managed inventory invalid.'
  if test_install; then jq -es 'length==1' "$work/$out.raw"; fi
  jq -e '.version==4 and (.lineage|test("^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$")) and
    (.serial|type=="number" and .>=0 and .==floor) and (.resources|type=="array") and
    all(.resources[]; (.mode=="data" or .mode=="managed") and (.instances|type=="array") and
      all(.instances[]; .deposed==null and .status==null and (.attributes|type=="object")))' "$work/$out.raw"
  terraform show -json "$work/$out.raw" > "$work/$out.json"
  if test_install; then
    jq -es 'length==1 and (.[0]|type=="object" and
      ((.format_version|type=="string") or (.values|type=="object")) and
      ((has("values")|not) or (.values|type=="object")))' "$work/$out.json"
  fi
  jq '[.values.root_module|recurse(.child_modules[]?)|.resources[]?|select(.mode=="managed")]' "$work/$out.json" > "$work/$out.objects"
  jq -e --slurpfile r "$work/$out.raw" 'length==([$r[0].resources[]|select(.mode=="managed")|.instances[]]|length)' "$work/$out.objects"
}
inputs() {
  git -C "$GITHUB_WORKSPACE" diff --exit-code HEAD -- infra console-ui scripts .github
  if test_install; then
    # Native configuration references stop at local.backends. Compare the
    # effective directories (including ignored overrides) and linked bytes.
    local reviewed dir
    reviewed=$(mktemp -d "$work/reviewed.XXXXXXXX")
    git -C "$GITHUB_WORKSPACE" archive "$CANDIDATE_SHA" infra/terraform-stack/{envs/stack,modules} \
      infra/terraform/{envs/stack,modules} | tar -xf - -C "$reviewed"
    for dir in infra/terraform-stack/{envs/stack,modules}; do
      diff -qr --no-dereference "$reviewed/$dir" "$GITHUB_WORKSPACE/$dir"
      diff -qr "$reviewed/$dir" "$GITHUB_WORKSPACE/$dir"
    done
    rm -rf -- "$reviewed"
  fi
  find -L . ../../modules "$TF_DATA_DIR" "$work/bundle" "$work/assets" ../../../terraform/test-diagnostic/supply.json -type f \
    ! -name '*.log' ! -name '.terraform.tfstate.lock.info' -print0 | LC_ALL=C sort -z | xargs -0 sha256sum
}
console_empty() {
  aws s3api list-objects-v2 --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID" --no-paginate |
    jq -es 'length==1 and (.[0]|.IsTruncated==false and .KeyCount==0 and (.Contents//[])==[])'
}
clean_start() {
  jq -e 'length==0' "$work/before.objects"
}
capture() {
  snapshot before
  local previous
  previous=$(jq -r '[.Versions[]|select(.Key==env.TF_STATE_KEY and .IsLatest==false)][0].VersionId//empty' "$work/before.history")
  if [[ -n $previous ]]; then
    if test_install; then
      state_api get-object --key "$TF_STATE_KEY" --version-id "$previous" "$work/previous.raw" > "$work/previous.meta"
      jq -es --slurpfile versions "$work/before.state-versions" --argjson size "$(wc -c < "$work/previous.raw")" '
        select(length==1)|.[0]|(has("Error")|not) and ((has("DeleteMarker")|not) or .DeleteMarker==false) and
        (.ServerSideEncryption|IN("AES256","aws:kms")) and .ContentLength==$size and
        {VersionId,ETag,Size:$size}==$versions[0][1]' "$work/previous.meta"
      jq -es 'length==1 and (.[0]|.version==4 and (.serial|type=="number" and .>=0 and .==floor))' "$work/previous.raw"
    else
      state_api get-object --key "$TF_STATE_KEY" --version-id "$previous" "$work/previous.raw" |
        jq -e --arg id "$previous" '.VersionId==$id and (.ServerSideEncryption|IN("AES256","aws:kms"))'
    fi
    jq -e --slurpfile prior "$work/previous.raw" '.lineage==$prior[0].lineage and
      (.serial>$prior[0].serial or .==$prior[0])' "$work/before.raw"
  fi
  inputs > "$work/inputs"
  if clean_start; then
    [[ $remove == false ]]
    if test_install; then
      jq -e 'all(.[]; .type=="random_password" and .provider_name=="registry.terraform.io/hashicorp/random")' "$work/before.objects"
    fi
    console_empty
  else
    generation before
    verify_key "$work/before.objects"
  fi
}
seal() {
  [[ -s $work/review.tfplan && ! -L $work/review.tfplan ]]
  chmod 400 "$work/review.tfplan"
  sha256sum "$work/review.tfplan" > "$work/seal"
}
# Output-only changes can return 2 with zero resource counts.
plan_counts() {
  jq -ner --argjson rc "$1" '
    [inputs | select(.type=="change_summary") | .changes] |
    select(length==1) | .[0] |
    select(.operation=="plan" and .remove==0 and
      all(.add,.change; type=="number" and .>=0 and .==floor) and
      ($rc==2 or ($rc==0 and .add==0 and .change==0))) |
    "Terraform plan: add \(.add), change \(.change), remove \(.remove)."'
}

unchanged() {
  snapshot current
  cmp "$work/before.raw" "$work/current.raw"
  cmp "$work/before.meta" "$work/current.meta"
  if jq -e 'length>1' "$work/current.objects"; then verify_key "$work/current.objects"; fi
  inputs | cmp "$work/inputs" -
  sha256sum --check --strict "$work/seal"
}
apply_checked() {
  unchanged
  if [[ $remove == false ]]; then
    if clean_start; then
      console_empty
    else
      generation before
    fi
    [[ $(hash "$work/bundle/release-manifest.json") == "$MANIFEST_SHA256" ]]
    [[ $(hash "$work/release.zip") == "$ARCHIVE_SHA256" ]]
  fi
  (cd "$GITHUB_WORKSPACE" && bash scripts/stack-authority.sh)
  inputs | cmp "$work/inputs" -
  local failure='Apply or resulting state continuity not verified.'
  apply_once
  snapshot after
  jq -e --slurpfile old "$work/before.raw" --slurpfile plan "$work/plan.json" '
    .lineage==$old[0].lineage and .serial>=$old[0].serial and (.serial>$old[0].serial or
    all($plan[0].resource_changes[]; .change.actions==["no-op"]))' "$work/after.raw"
  if test_install; then
    local advanced
    advanced=$(jq --slurpfile old "$work/before.raw" '.serial>$old[0].serial' "$work/after.raw")
    if [[ $advanced != true ]]; then cmp "$work/before.raw" "$work/after.raw"; fi
    if [[ $(< "$work/before.mode") == Unversioned ]]; then return; fi
  fi
  jq -e --slurpfile old "$work/before.history" '
    [.Versions[]|select(.Key==env.TF_STATE_KEY)|.VersionId] as $ids |
    all($old[0].Versions[]|select(.Key==env.TF_STATE_KEY); .VersionId as $v|$ids|index($v)!=null)' "$work/after.history"
}
# The provider can put its whole message (including identifiers) in summary.
# Publish only known literals and verified source coordinates, never excerpts.
terraform_diagnostics() {
  local report count incomplete text file line source target body n=0 hint
  local title='TEST INSTALL — Terraform APPLY' phase=apply
  if (( $# )); then
    phase="$1 (exit $2)"
    title="TEARDOWN — Terraform $phase"
    cd "$GITHUB_WORKSPACE/infra/terraform-stack/envs/stack"
  fi
  if ! report=$(jq -Rner --arg teardown "${1:-}" '
    def definition_error:
      select(test("\\Ainvalid Step Functions State Machine definition: " +
        "(?:(?:ERROR|WARNING) \\([A-Z0-9_]+\\): [^\\r\\n]*\\n)*ERROR \\(DUPLICATE_STATE_NAME\\): ")) |
      "SFN: ValidateStateMachineDefinition — DUPLICATE_STATE_NAME";
    def safe_codes:
      ["AccessDenied","AccessDeniedException","UnauthorizedOperation",
       "ResourceConflictException","ResourceInUseException","EntityAlreadyExists",
       "BucketAlreadyExists","BucketAlreadyOwnedByYou","InvalidChangeBatch",
       "InvalidParameterValueException","InvalidParameterValue","InvalidArgument",
       "ValidationException","ValidationError","ResourceNotFoundException","NoSuchEntity",
       "BadRequestException","InvalidInput","InvalidInputException","Throttling",
       "ThrottlingException","TooManyRequestsException","LimitExceededException",
       "ServiceException","InternalFailure","RequestTimeout","RequestTimeoutException",
       "ConflictException","NotFoundException","UnauthorizedException",
       "KMSInvalidStateException","DisabledException","MalformedPolicyDocumentException",
       "InvalidArnException","DependencyTimeoutException","KMSInternalException",
       "AlreadyExistsException"];
    def provider:
      capture("(?:\\A|: )operation error (?<call>" +
        (if $teardown=="" then "" else "S3: (?:HeadObject|GetObject|DeleteBucket)|Lambda: DeleteFunction|" +
          "IAM: (?:DeleteRole|DeleteRolePolicy|DetachRolePolicy|DeletePolicy|DeletePolicyVersion|DeleteServiceLinkedRole)|" +
          "KMS: (?:ScheduleKeyDeletion|CancelKeyDeletion|DisableKey|DeleteAlias)|" +
          "EC2: DetachInternetGateway|(?:API Gateway|ApiGateway|APIGateway)(?: V2|V2)?: DeleteDomainName|" +
          "(?:SFN|Step Functions): DeleteStateMachine|" +
          "DynamoDB: DeleteTable|EC2: DeleteSecurityGroup|CloudFront: DeleteDistribution|ACM: DeleteCertificate|" end) +
        "(?:SFN|Step Functions): (?:ValidateStateMachineDefinition|CreateStateMachine|UpdateStateMachine|DescribeStateMachine)|" +
        "Lambda: (?:CreateFunction|UpdateFunctionCode|UpdateFunctionConfiguration|AddPermission|CreateEventSourceMapping)|" +
        "IAM: (?:CreateRole|CreatePolicy|CreateServiceLinkedRole|PutRolePolicy|AttachRolePolicy)|DynamoDB: (?:CreateTable|UpdateTable)|" +
        "KMS: (?:CreateKey|PutKeyPolicy|TagResource|UntagResource|EnableKey|EnableKeyRotation|UpdateKeyDescription|GetKeyPolicy|DescribeKey|ListResourceTags)|" +
        "S3: (?:CreateBucket|PutObject|PutBucketPolicy)|Route 53: ChangeResourceRecordSets|" +
        "CloudFront: (?:CreateCachePolicy|CreateDistribution|UpdateDistribution)|EC2: (?:CreateVpc|CreateSubnet|CreateSecurityGroup)|" +
        "(?:API Gateway V2|ApiGatewayV2|APIGatewayV2): (?:CreateAuthorizer|UpdateAuthorizer|CreateStage|UpdateStage|CreateDomainName)|" +
        "(?:API Gateway|ApiGateway|APIGateway): (?:CreateStage|UpdateStage|CreateDomainName|CreateRestApi|CreateDeployment)|" +
        "ACM: RequestCertificate|Elastic Load Balancing v2: CreateLoadBalancer" +
        "), (?:https response error StatusCode: (?<status>400|401|403|404|409|412|429|500|502|503|504), " +
        "RequestID: [^,\\r\\n]{0,128}, (?:HostID: [^,\\r\\n]{0,256}, )?(?:api error )?(?<code>[A-Za-z0-9]+):(?<reason>[^\\r\\n]*)" +
        "|(?<timeout>context deadline exceeded)\\z)") |
      if .timeout then .call + " — context deadline exceeded"
      else .call + " — HTTP " + .status + " — " +
        (.code as $c | (if $teardown=="" then [] else ["BucketNotEmpty","DependencyViolation","DeleteConflict","ResourceInUse"] end) +
         (if (.call | test("^(SFN|Step Functions): ")) then ["InvalidDefinition","StateMachineAlreadyExists","StateMachineDoesNotExist"] else [] end) +
         safe_codes |
          map(select(.==$c)) | .[0] // "exception withheld") +
        (.reason as $raw | .call as $call |
         if (.call | test("^IAM: (CreateRole|CreatePolicy|DeleteRole|DeleteRolePolicy|DetachRolePolicy|DeletePolicy|DeletePolicyVersion|DeleteServiceLinkedRole)$")) and
            (.code=="AccessDenied" or .code=="AccessDeniedException") and
            ($raw | contains("because no identity-based policy allows the iam:" + ($call | split(": ")[1]) + " action")) then
           " — missing identity-based permission"
         elif .call=="IAM: CreateServiceLinkedRole" and
            (.code=="EntityAlreadyExists" or ((.code=="InvalidInput" or .code=="InvalidInputException") and
            ($raw | test("Service role name [^\\r\\n]+ has been taken|service.linked role already exists";"i")))) then
           " — service-linked role already exists"
         elif .call=="CloudFront: CreateCachePolicy" and .code=="InvalidArgument" and
            ($raw | test("QueryStringBehavior is invalid for policy with caching disabled";"i")) then
           " — invalid query string behavior with caching disabled"
         elif (.call | test(": (CreateStage|UpdateStage)$")) and .code=="BadRequestException" and
            ($raw | contains("CloudWatch Logs role ARN must be set in account settings to enable logging")) then
           " — CloudWatch Logs role ARN must be set in account settings to enable logging"
         else "" end)
      end;
    def provider_context:
      capture("(?:\\A|: )operation error [^,\\r\\n]{1,200}, " +
        "(?:https response error StatusCode: (?<status>400|401|403|404|409|412|429|500|502|503|504), " +
        "RequestID: [^,\\r\\n]{0,128}, (?:HostID: [^,\\r\\n]{0,256}, )?(?:api error )?(?<code>[A-Za-z0-9]{1,64}):[^\\r\\n]*" +
        "|(?<timeout>context deadline exceeded)\\z)") |
      if .timeout then " — context deadline exceeded"
      else " — HTTP " + .status + " — " +
        (.code as $c | safe_codes | map(select(.==$c)) | .[0] // "exception withheld")
      end;
    def message:
      .summary as $s |
      (first((.summary,.detail) | strings | (definition_error // provider)) //
        ((if $teardown=="" then [] else ["Instance cannot be destroyed","Failed to load state","Error refreshing state",
          "Unclosed configuration block","Missing type for resource","No value for required variable","Failed to install provider",
          "Error configuring the backend","No valid credential sources found"] end) +
         ["Error acquiring the state lock","Failed to save state","Error saving state",
          "Provider produced inconsistent result after apply","Plugin did not respond",
          "Resource precondition failed","Resource postcondition failed","Output precondition failed",
          "Invalid function argument","Invalid value for input variable","Missing required argument",
          "Unsupported argument","Invalid index","Error in function call","context deadline exceeded"] |
          map(select(.==$s)) | .[0]) //
        ("Unrecognized diagnostic; text withheld" +
         (first((.summary,.detail) | strings | provider_context) // "")));
    def location:
      (try (.range | .filename as $f | .start.line as $n |
        select($f | strings | test("\\A(\\.\\./\\.\\./modules/[a-zA-Z0-9_-]{1,64}/|\\./)?[a-zA-Z0-9_-]{1,80}\\.tf\\z")) |
        select($n | numbers | . > 0 and . <= 999999999 and . == floor) |
        [$f, ($n | floor)])) // [];
    reduce inputs as $raw ({count:0,incomplete:false,rows:[]};
      ($raw | fromjson? // null) as $e |
      if ($e | type)!="object" or ($e.type | type)!="string" then .incomplete=true
      elif $e.type!="diagnostic" then .
      elif ($e.diagnostic | type)!="object" then .incomplete=true
      elif $e.diagnostic.severity=="warning" then .
      elif $e.diagnostic.severity!="error" then .incomplete=true
      else .count+=1 |
        if .count<=32 then .rows+=[($e.diagnostic | [message] + location)] else . end
      end) | [.count,.incomplete], .rows[] | @tsv
  ' "$work/${1:-apply}.ui"); then
    printf '::error::Terraform %s failed; diagnostics unavailable. Stop and reconcile privately.\n' "$phase" >&3
    return
  fi
  {
    read -r count incomplete
    body="### $title failed ($count error diagnostics)"
    if [[ $incomplete == true || $count == 0 ]]; then
      body+=$'\n\nDiagnostic stream incomplete or unavailable; cause undetermined for missing events.'
    fi
    body+=$'\n'
    while IFS=$'\t' read -r text file line; do
      body+=$'\n'"$((++n)). $text"
      if [[ -n $file && -f $file ]] &&
          source=$(git ls-files --error-unmatch --full-name -- "$file") &&
          target=$(realpath -e --relative-to=../../../.. -- "$file") &&
          [[ $target == "$source" || $target == "${source/terraform-stack/terraform}" ]] &&
          git ls-files --error-unmatch -- "../../../../$target" >/dev/null; then
        body+=" at \`$source:$line\`"
      fi
    done
  } <<< "$report"
  if (( count > n )); then body+=$'\n\n'"$((count-n)) additional errors omitted (limit 32)."; fi
  printf '%s\n' "$body" >&3
  if [[ -f ${GITHUB_STEP_SUMMARY:-} ]] &&
      printf '\n%s\n\nStop and reconcile privately before a fresh approval.\n' "$body" >> "$GITHUB_STEP_SUMMARY"; then
    hint='See the TEST INSTALL job summary.'
    if (( $# )); then hint='See the TEARDOWN job summary.'; fi
  else
    hint='Job summary unavailable. See sanitized errors in this step.'
  fi
  printf '::error::Terraform %s failed; error diagnostics: %d. %s Stop and reconcile privately.\n' "$phase" "$count" "$hint" >&3
}
apply_once() {
  sha256sum --check --strict "$work/seal"
  unset GH_TOKEN
  mkdir "$work/apply-started"
  if ! terraform apply -json -input=false -lock=true -lock-timeout=60s "$work/review.tfplan" > "$work/apply.ui"; then
    if test_install; then
      terraform_diagnostics
      return 1
    fi
    local errors
    errors=$(jq -n 'reduce inputs as $event (0; if $event.type=="diagnostic" and $event.diagnostic.severity=="error" then .+1 else . end)' "$work/apply.ui")
    printf '::error::Terraform apply failed; error diagnostics: %d. Stop and reconcile privately.\n' "$errors" >&3
    return 1
  fi
  printf 'Applied SHA-256 `%s` once.\n' "$(cut -d' ' -f1 "$work/seal")" >> "$GITHUB_STEP_SUMMARY"
}

# Recover the candidate from the last successful native INSTALL job, not
# a caller parameter or a consensus of live code hashes.
prior_release() {
  # PROD has no independently accepted installed release record. A TEST
  # success (even at the same commit) is never PROD installation evidence.
  [[ $TARGET == test ]] || return 1
  local api="repos/$GITHUB_REPOSITORY/actions" run sha candidate ci artifact
  # Successful no-op admissions (docs/infra/mixed) are not installations.
  gh api "$api/workflows/deploy-product.yml/runs?branch=main&status=success&per_page=100" |
    jq -ec '.workflow_runs[]|select(.path==".github/workflows/deploy-product.yml" and
      .repository.id==1464183820 and .head_repository.id==1464183820 and .run_attempt==1 and
      (.event|IN("workflow_run","workflow_dispatch")) and .conclusion=="success" and .head_branch=="main")' > "$work/successes"
  local record
  : > "$work/installed"
  while read -r record; do
    run=$(jq -er '.id|numbers' <<< "$record")
    gh api "$api/runs/$run/jobs?per_page=100" > "$work/jobs"
    jq -e '.total_count==(.jobs|length)' "$work/jobs"
    if jq -e 'any(.jobs[];.conclusion=="success" and (.name|contains("TEST INSTALL (PLAN + APPLY")))' "$work/jobs"; then
      echo "$record" > "$work/installed"
      break
    fi
  done < "$work/successes"
  [[ -s $work/installed ]]
  run=$(jq -er '.id|numbers' "$work/installed")
  sha=$(jq -er '.head_sha|select(test("^[a-f0-9]{40}$"))' "$work/installed")
  candidate=$(gh api "$api/runs/$run/jobs?per_page=100" | jq -er --arg sha "$sha" '
    select(.total_count==(.jobs|length))|[.jobs[]|select(.conclusion=="success" and .head_sha==$sha and
     (.name|contains("TEST INSTALL (PLAN + APPLY, temporary .tflock) / "+$sha+" / CI attempt ")))|
     .name|split(" / ")|last]|select(length==1)|.[0]|select(test("^[1-9][0-9]*:[1-9][0-9]*:[a-f0-9]{64}$"))')
  IFS=: read -r ci artifact _ <<< "$candidate"
  gh api "$api/runs/$ci" | jq -e --arg sha "$sha" '.head_sha==$sha and .repository.id==1464183820 and
    .event=="push" and .head_branch=="main" and .path==".github/workflows/ci.yml" and .conclusion=="success"'
  gh api "$api/artifacts/$artifact" | jq -e --arg sha "$sha" --arg candidate "$candidate" --arg ci "$ci" '
    select(.name==("bundle-"+$sha+"-"+$ci) and .expired==false and (.expires_at|fromdate)>now and
      .workflow_run.head_sha==$sha and .workflow_run.repository_id==1464183820 and
      (.workflow_run.id|tostring)==$ci and (.digest|test("^sha256:[a-f0-9]{64}$"))) |
      {candidate:$candidate,commit:$sha,archive_sha256:(.digest|ltrimstr("sha256:"))}' > "$work/release.current"
  if [[ -f $work/installed-release ]]; then cmp "$work/installed-release" "$work/release.current"
  else cp "$work/release.current" "$work/installed-release"; fi
}

aws_asset_compare() {
  local version
  version=$(jq -er --arg k "$1" '[.[]|select(.type=="aws_s3_object" and .values.key==$k)|.values.version_id]|
    select(length==1)|.[0]|strings|select(length>0)' "$2")
  aws s3api get-object --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID" --key "$1" "$work/asset" |
    jq -e --arg v "$version" '.VersionId==$v'
  cmp "$work/asset" -
}

check_policy() {
  local arn=$1 qualifier=$2 objects=$3
  local -a args=()
  [[ -z $qualifier ]] || args=(--qualifier "$qualifier")
  jq --arg fn "${arn##*:}" --arg q "$qualifier" --arg resource "$arn${qualifier:+:$qualifier}" '
    [.[]|select(.type=="aws_lambda_permission")|.values|
      select(.function_name==$fn and (.qualifier//"")==$q)|
      if .principal!="apigateway.amazonaws.com" or .action!="lambda:InvokeFunction" or
        (.source_arn|startswith("arn:aws:execute-api:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":")|not)
      then error("unexpected grant") else
        {Sid:.statement_id,Effect:"Allow",Resource:$resource,Action:.action,Principal:{Service:.principal},
         Condition:{ArnLike:{"AWS:SourceArn":.source_arn}}} end]|sort_by(.Sid)' "$objects" > "$work/grants"
  if aws lambda get-policy --function-name "$arn" "${args[@]}" > "$work/policy" 2>"$work/policy.err"; then
    jq -e --slurpfile g "$work/grants" '(.Policy|fromjson|.Statement|sort_by(.Sid))==$g[0]' "$work/policy"
  else
    jq -e 'length==0' "$work/grants"
    grep -q '^An error occurred (ResourceNotFoundException) when calling the GetPolicy operation:' "$work/policy.err"
  fi
}

generation() {
  local phase=$1 objects="$work/$1.objects" digest name version q arn file
  [[ $phase != installed ]] || objects="$work/after.objects"
  if [[ $phase == before ]]; then
    # Do not use a consensus of live hashes as a release record.
    local candidate id failure='Prior successful TEST INSTALL or immutable release missing or invalid.'
    if test_install && [[ -f $work/current.mode ]]; then [[ -s $work/installed-release ]]; fi
    prior_release
    candidate=$(jq -er .candidate "$work/installed-release")
    id=${candidate#*:}
    gh api "repos/$GITHUB_REPOSITORY/actions/artifacts/${id%%:*}/zip" > "$work/prior.zip"
    [[ $(hash "$work/prior.zip") == "$(jq -er .archive_sha256 "$work/installed-release")" ]]
    unzip -p "$work/prior.zip" release-manifest.json > "$work/prior"
    [[ $(hash "$work/prior") == "${candidate##*:}" ]]
    jq -e --slurpfile r "$work/installed-release" '.source_commit==$r[0].commit and .source_ref=="refs/heads/main"
      and .repository==env.GITHUB_REPOSITORY' "$work/prior"
    unzip -p "$work/prior.zip" console/console.zip > "$work/prior-console"
    [[ $(hash "$work/prior-console") == "$(jq -er .packages.console.sha256 "$work/prior")" ]]
    unzip -Z1 "$work/prior-console" > "$work/prior-files"
    [[ $(wc -l < "$work/prior-files") == 15 && $(sort -u "$work/prior-files" | wc -l) == 15 ]]
    while read -r file; do
      [[ $file =~ ^[a-zA-Z0-9./_-]+$ && $file != *..* ]]
      failure='Prior console asset verification failed.'
      unzip -p "$work/prior-console" "$file" | aws_asset_compare "$file" "$objects"
    done < "$work/prior-files"
    failure='Prior successful TEST INSTALL or immutable release missing or invalid.'
    unzip -p "$work/prior.zip" lambda/lambda.zip > "$work/prior-lambda"
    [[ $(hash "$work/prior-lambda") == "$(jq -er .packages.lambda.sha256 "$work/prior")" ]]
    digest=$(openssl dgst -sha256 -binary "$work/prior-lambda" | base64 -w0)
    failure='Prior serving generation not verified.'
  else
    digest=$(jq -er .sha256_b64 "$work/bundle/lambda/artifact-manifest.json")
  fi
  jq -e --slurpfile contract "$work/contract" --rawfile header "$work/header" --argjson inventory true --arg prefix "$prefix" -f "$GITHUB_WORKSPACE/scripts/stack-effects.jq" "$objects"
  for name in acl processor network issuer console-api ws-authorizer ws-notifier; do
    arn="arn:aws:lambda:$AWS_REGION:$AWS_ACCOUNT_ID:function:$prefix$name"
    jq -e --arg arn "$arn" --arg digest "$digest" '
      [.[]|select(.type=="aws_lambda_function")|.values|select(.arn==$arn and .code_sha256==$digest)]
      |select(length==1)|.[0]|select(.function_name==($arn|split(":")|last) and
        .role==("arn:aws:iam::"+env.AWS_ACCOUNT_ID+":role/"+.function_name) and
        (.layers//[])==[] and .runtime=="java25" and .architectures==["arm64"])' "$objects" > "$work/function"
    version=$(jq -er 'if .publish then .version|select(test("^[1-9][0-9]*$")) else "" end' "$work/function")
    case "$name" in
      acl|processor|network|issuer)
        [[ -n $version ]]
        jq -e --arg v "$version" --arg fn "$prefix$name" '[.[]|select(.type=="aws_lambda_alias")|.values|
          select(.name==env.TARGET and .function_name==$fn and .function_version==$v)]|length==1' "$objects" ;;
      *) [[ -z $version ]] ;;
    esac
    aws lambda list-aliases --function-name "$arn" | jq -e --arg v "$version" '
      if $v=="" then .Aliases==[] else (.Aliases|length==1) and (.Aliases[0]|
        .Name==env.TARGET and .FunctionVersion==$v and (.RoutingConfig.AdditionalVersionWeights//{})=={}) end'
    check_policy "$arn" "" "$objects"
    if [[ -n $version ]]; then
      check_policy "$arn" "$version" "$objects"
      check_policy "$arn" "$TARGET" "$objects"
    fi
    for q in '$LATEST' ${version:+"$version"}; do
      local -a scope=()
      [[ $q == '$LATEST' ]] || scope=(--qualifier "$q")
      aws lambda get-function-configuration --function-name "$arn" "${scope[@]}" > "$work/live"
      jq -e --arg q "$q" --slurpfile f "$work/function" '
        $f[0] as $s | .State=="Active" and (.LastUpdateStatus//"Successful")=="Successful" and
        .FunctionName==$s.function_name and .Version==$q and .CodeSha256==$s.code_sha256 and
        .FunctionArn==($s.arn+(if $q=="$LATEST" then "" else ":"+$q end)) and
        .Runtime==$s.runtime and .Role==$s.role and .Handler==$s.handler and .Architectures==$s.architectures and
        .MemorySize==$s.memory_size and .Timeout==$s.timeout and .Environment.Variables==$s.environment[0].variables and
        .Environment.Variables.ENVIRONMENT==env.TARGET and .Environment.Error==null and
        (.Layers//[])==[] and (.FileSystemConfigs//[])==[] and (.VpcConfig.VpcId//"")=="" and
        (.DeadLetterConfig.TargetArn//"")=="" and .PackageType=="Zip" and
        ($q!="$LATEST" or (.LastModified==$s.last_modified and (.LastModified|type=="string"))) and
        (.RevisionId|type=="string" and length>0)' "$work/live"
      local prior="$work/prior-$name-$q" expected="$work/expected-$name-$q"
      jq -er .RevisionId "$work/live" > "$work/revision"
      case $phase in
        before)
          if [[ -f $prior ]]; then cmp "$prior" "$work/revision"; else cp "$work/revision" "$prior"; fi ;;
        installed)
          if jq -e --arg fn "$prefix$name" 'any(.resource_changes[];.type=="aws_lambda_function" and
             .change.after.function_name==$fn and .change.actions==["no-op"])' "$work/plan.json"; then
            cmp "$prior" "$work/revision"
            jq -e --slurpfile f "$work/function" 'any(.[];.type=="aws_lambda_function" and
              .values.arn==$f[0].arn and .values.code_sha256==$f[0].code_sha256 and
              .values.version==$f[0].version and .values.last_modified==$f[0].last_modified)' "$work/before.objects"
          elif [[ -f $prior ]]; then
            [[ $q == '$LATEST' && $(cat "$prior") != "$(cat "$work/revision")" ]]
          fi
          if [[ -f $expected ]]; then cmp "$expected" "$work/revision"; else cp "$work/revision" "$expected"; fi ;;
        after) cmp "$expected" "$work/revision" ;;
        *) return 1 ;;
      esac
    done
  done
}

verify_outputs() {
  local key_hash
  key_hash=$(jq -jer '.[]|select(.address=="aws_kms_key.issuer")|.values.arn' "$work/after.objects" | sha256sum | cut -d' ' -f1)
  jq -e --slurpfile plan "$work/plan.json" '
    def inventory: map({address,type,provider_name})|sort_by(.address);
    inventory==([$plan[0].resource_changes[]|select(.mode=="managed")]|inventory)' "$work/after.objects"
  jq -e --arg bucket "$bucket" --slurpfile contract "$work/contract" --arg key "$key_hash" --arg prefix "$prefix" --slurpfile objects "$work/after.objects" --slurpfile plan "$work/plan.json" '
    def obj($a): [$objects[0][]|select(.address==$a)|.values]|select(length==1)|.[0];
    .values.outputs|map_values(.value) | . as $actual |
    (keys==([$plan[0].output_changes|to_entries[]|select(.value.after!=null or .value.after_unknown==true)|.key]|sort))
    and .console_api_endpoint_disabled==true and .console_url==("https://console."+env.BASE_DOMAIN)
    and .acl_api_url==("https://acl."+env.BASE_DOMAIN) and .ws_url==("wss://ws."+env.BASE_DOMAIN)
    and .issuer_url==("https://auth."+env.BASE_DOMAIN+"/realms/acq-test")
    and .processor_api_url==("https://processor."+env.BASE_DOMAIN) and .console_api_origin==("api."+env.BASE_DOMAIN)
    and .console_bucket_name==$bucket and .issuer_key_sha256==$key and .deploy_role_arn==null
    and .table_names==(["journal","events","issuer_truth","registry","connections","assertion_replay"]|
      map({key:.,value:($prefix+gsub("_";"-"))})|from_entries)
    and .console_distribution_id==$contract[0].distribution
    and .acl_api_id==obj("module.mtls_acl.aws_api_gateway_rest_api.this").id
    and .processor_api_id==obj("module.mtls_processor.aws_api_gateway_rest_api.this").id
    and .acl_api_id!=.processor_api_id
    and all(["acl","processor"][]; . as $n |
      $actual[$n+"_role_arn"]==("arn:aws:iam::"+env.AWS_ACCOUNT_ID+":role/"+$prefix+$n))
    and .version_read_arn==("arn:aws:execute-api:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":"+.acl_api_id+"/v1/GET/version")
    and all($plan[0].output_changes|to_entries[]; . as $o|$o.value.after_unknown==true or
      $o.value.after==$actual[$o.key])' "$work/after.json"
}
routes() {
  local name api deployment
  jq -e --arg p "$prefix" '
    . as $objects |
    def obj($a): [$objects[]|select(.address==$a)|.values]|if length==1 then .[0] else error("route inventory") end;
    def serving($n):
      ("module.mtls_"+$n+".aws_api_gateway_") as $m |
      obj($m+"rest_api.this").id as $api |
      obj($m+"deployment.this") as $d |
      obj($m+"stage.this") as $s |
      obj($m+"base_path_mapping.this") as $b |
      $d.rest_api_id==$api and $s.rest_api_id==$api and $s.stage_name=="v1" and $s.deployment_id==$d.id and
      $b.api_id==$api and $b.stage_name=="v1" and ($b.base_path//"")=="" and $b.domain_name==($n+"."+env.BASE_DOMAIN) and
      all(["proxy", (if $n=="acl" then "version[0]" else empty end)][]; . as $route |
        obj($m+"resource."+$route) as $r |
        obj($m+"method."+(if .=="proxy" then "proxy_any" else . end)) as $method |
        obj($m+"integration."+$route) as $i |
        $r.rest_api_id==$api and $r.path==(if .=="proxy" then "/{proxy+}" else "/version" end) and
        $method.rest_api_id==$api and $method.resource_id==$r.id and $method.authorization=="AWS_IAM" and
        ($method.authorizer_id//"")=="" and $method.http_method==(if .=="proxy" then "POST" else "GET" end) and
        $i.rest_api_id==$api and $i.resource_id==$r.id and $i.http_method==$method.http_method and
        $i.type=="AWS_PROXY" and $i.integration_http_method=="POST" and ($i.credentials//"")=="" and
        $i.uri==("arn:aws:apigateway:"+env.AWS_REGION+":lambda:path/2015-03-31/functions/arn:aws:lambda:"+
          env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":function:"+$p+$n+":"+env.TARGET+"/invocations"));
    ([.[]|select(.type=="aws_api_gateway_method")]|length==3) and
    ([.[]|select(.type=="aws_api_gateway_integration")]|length==3) and
    (all(.[];.type!="aws_api_gateway_authorizer")) and serving("acl") and serving("processor")' "$work/after.objects"
  for name in acl processor; do
    api=$(jq -er --arg n "$name" '.values.outputs[$n+"_api_id"].value' "$work/after.json")
    deployment=$(jq -er --arg n "$name" '.[]|select(.address==("module.mtls_"+$n+".aws_api_gateway_deployment.this"))|.values.id' "$work/after.objects")
    [[ $api =~ ^[a-z0-9]+$ && $deployment =~ ^[a-z0-9]+$ ]]
    aws apigateway get-base-path-mappings --domain-name "$name.$BASE_DOMAIN" |
      jq -e --arg api "$api" '.position==null and (.items|length==1) and
        (.items[0]|.basePath=="(none)" and .restApiId==$api and .stage=="v1")'
    aws apigateway get-stage --rest-api-id "$api" --stage-name v1 |
      jq -e --arg d "$deployment" '.stageName=="v1" and .deploymentId==$d and (.canarySettings//{})=={}'
    aws apigateway get-export --rest-api-id "$api" --stage-name v1 --export-type oas30 \
      --parameters extensions=apigateway --accepts application/json "$work/routes"
    jq -e --arg n "$name" --arg fn "$prefix$name" '
      .components.securitySchemes as $schemes |
      def route: .security==[{sigv4:[]}] and
        (.["x-amazon-apigateway-integration"] |
        .type=="aws_proxy" and .httpMethod=="POST" and
        .credentials==null and
        .uri==("arn:aws:apigateway:"+env.AWS_REGION+":lambda:path/2015-03-31/functions/arn:aws:lambda:"+
          env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":function:"+$fn+":"+env.TARGET+"/invocations"));
      ($schemes|keys)==["sigv4"] and ($schemes.sigv4|.type=="apiKey" and .in=="header" and
        .name=="Authorization" and .["x-amazon-apigateway-authtype"]=="awsSigv4") and
      all(..|objects;has("x-amazon-apigateway-authorizer")|not) and
      (.paths|map_values(keys-["parameters"]))==({"/{proxy+}":["post"]}+
        (if $n=="acl" then {"/version":["get"]} else {} end)) and
      (.paths["/{proxy+}"].post|route) and ($n!="acl" or (.paths["/version"].get|route))' "$work/routes"
  done
}
keycloak_ready() {
  local name="${prefix}keycloak" ecs="arn:aws:ecs:$AWS_REGION:$AWS_ACCOUNT_ID" definition task
  local digest=sha256:95de2c5998d1992acdaea863aa4c71054cce7ee2e07db80936c8785564308c4e
  definition=$(jq -er .task "$work/contract")
  [[ $definition == "$ecs:task-definition/$name:"* && ${definition##*:} =~ ^[1-9][0-9]*$ ]]
  aws ecs describe-services --cluster "$name" --services "$name" |
    jq -e --arg cluster "$ecs:cluster/$name" --arg name "$name" --arg d "$definition" '
      .failures==[] and (.services|length==1) and (.services[0]|.clusterArn==$cluster and .serviceName==$name and
        .status=="ACTIVE" and .runningCount==1 and .desiredCount==1 and .pendingCount==0 and .taskDefinition==$d and
        (.deployments|length==1) and (.deployments[0]|.status=="PRIMARY" and .rolloutState=="COMPLETED" and
          .taskDefinition==$d and .runningCount==1))'
  task=$(aws ecs list-tasks --cluster "$name" --service-name "$name" --desired-status RUNNING |
    jq -er 'select(.nextToken==null and (.taskArns|length==1))|.taskArns[0]')
  [[ $task == "$ecs:task/$name/"?* ]]
  aws ecs describe-tasks --cluster "$name" --tasks "$task" |
    jq -e --arg task "$task" --arg cluster "$ecs:cluster/$name" --arg name "$name" --arg d "$definition" --arg digest "$digest" '
      .failures==[] and (.tasks|length==1) and (.tasks[0]|.taskArn==$task and .clusterArn==$cluster and
        .group==("service:"+$name) and .taskDefinitionArn==$d and .lastStatus=="RUNNING" and .desiredStatus=="RUNNING" and
        (.containers|length==1) and (.containers[0]|.name=="keycloak" and .lastStatus=="RUNNING" and
          .image==("quay.io/keycloak/keycloak@"+$digest) and .imageDigest==$digest))'
}
verify_install() {
  local arn
  verify_outputs
  generation installed
  routes
  foundation_ready
  verify_key "$work/after.objects"
  smoke
  generation after
}
smoke() {
  local issuer="https://auth.$BASE_DOMAIN/realms/acq-test" console="https://console.$BASE_DOMAIN" file
  local -a https=(-q --silent --proto '=https' --retry 4 --retry-delay 3 --retry-max-time 45 --retry-connrefused --max-time 15 --max-filesize 5242880 --output "$work/body" --write-out '%{http_code}')
  local attempt
  for attempt in {1..6}; do
    if [[ $(curl "${https[@]}" "$console/") == 200 ]] && cmp -s "$work/assets/index.html" "$work/body"; then break; fi
    (( attempt < 6 )) || return 1
    sleep 5
  done
  for file in "$work/assets/"{*,auth/*,js/*,js/token/*}; do
    [[ -f $file ]] || continue
    [[ $(curl "${https[@]}" "$console/${file#"$work/assets/"}") == 200 ]]
    cmp "$file" "$work/body"
  done
  [[ $(curl "${https[@]}" "$console/") == 200 ]]
  cmp "$work/assets/index.html" "$work/body"
  [[ $(curl "${https[@]}" "$console/auth/callback") == 200 ]]
  cmp "$work/assets/auth/callback.html" "$work/body"
  [[ $(curl "${https[@]}" "$console/config.json") == 200 ]]
  jq -e --arg issuer "$issuer" --slurpfile objects "$work/after.objects" '
    .==($objects[0][]|select(.address=="module.console.aws_s3_object.config")|.values.content|fromjson)
    and .environment=="test" and .pkce==true and .issuer==$issuer and .mode=="oidc" and .apiBaseUrl=="/api"' "$work/body"
  [[ $(curl "${https[@]}" "$issuer/.well-known/openid-configuration") == 200 ]]
  jq -e --arg i "$issuer" '.issuer==$i and .jwks_uri==($i+"/protocol/openid-connect/certs")
    and .authorization_endpoint==($i+"/protocol/openid-connect/auth") and .token_endpoint==($i+"/protocol/openid-connect/token")' "$work/body"
  [[ $(curl "${https[@]}" "$issuer/protocol/openid-connect/certs") == 200 ]]
  jq -e '(.keys|map(.kid)|length==(unique|length)) and any(.keys[];.use=="sig" and .alg=="RS256" and .kty=="RSA" and .e=="AQAB" and (.n|test("^[A-Za-z0-9_-]{342,683}$")))' "$work/body"
  local url="https://acl.$BASE_DOMAIN/version"
  [[ $(curl "${https[@]}" "$url") =~ ^40[13]$ ]]
  # Keep signing material out of argv, files, traces and the step summary.
  [[ $(printf 'user = "%s:%s"\nheader = "x-amz-security-token: %s"\n' \
    "${AWS_ACCESS_KEY_ID:?}" "${AWS_SECRET_ACCESS_KEY:?}" "${AWS_SESSION_TOKEN:?}" |
    curl "${https[@]}" --config - --aws-sigv4 "aws:amz:$AWS_REGION:execute-api" "$url") == 200 ]]
  jq -e --slurpfile objects "$work/after.objects" '.=={version:($objects[0][]|
    select(.address=="aws_lambda_alias.backend[\"acl\"]")|.values.function_version)}' "$work/body"
}

verify_key() {
  local arn
  local -r issuer_spec=ECC_NIST_EDWARDS25519
  arn=$(jq -er '.[]|select(.address=="aws_kms_key.issuer")|.values.arn' "$1")
  [[ $arn == arn:aws:kms:"$AWS_REGION":"$AWS_ACCOUNT_ID":key/* ]]
  aws kms describe-key --key-id "$arn" | jq -e --arg arn "$arn" --arg spec "$issuer_spec" '
    .KeyMetadata|.Arn==$arn and .Origin=="AWS_KMS" and .KeyState=="Enabled" and .KeyUsage=="SIGN_VERIFY" and
    .KeySpec==$spec and .MultiRegion==false'
  aws kms list-grants --key-id "$arn" | jq -e '.Grants==[]'
  aws kms get-public-key --key-id "$arn" | jq -er --arg arn "$arn" --arg spec "$issuer_spec" '
    select(.KeyId==$arn and .KeyUsage=="SIGN_VERIFY" and .KeySpec==$spec and
      (.SigningAlgorithms|index("ED25519_SHA_512")!=null))|
    .PublicKey|select(test("^MCowBQYDK2VwAyEA[A-Za-z0-9+/]{43}=$"))' |
    base64 -d | openssl pkey -pubin -inform DER -pubcheck -noout
  aws kms get-key-policy --key-id "$arn" --policy-name default |
    jq -e --slurpfile objects "$1" '(.Policy|fromjson)==($objects[0][]|select(.address=="aws_kms_key.issuer")|.values.policy|fromjson)'
}

# Regional singleton shared outside this product. Do not take over its IAM role.
gateway_logging() {
  aws apigateway get-account --region "$AWS_REGION" |
    jq -e '.cloudwatchRoleArn | strings | test("^arn:aws:iam::"+env.AWS_ACCOUNT_ID+":role/[A-Za-z0-9+=,.@_/-]+$")'
}

validate_contract() {
  jq -es --arg prefix "$prefix" --arg bucket "$bucket" '
    length==1 and (.[0] |
    .version==1 and (.digest|test("^[a-f0-9]{64}$")) and .digest==env.TF_VAR_foundation_sha256 and
    .region==env.AWS_REGION and .account==env.AWS_ACCOUNT_ID and .zone==env.DNS_ZONE_ID and
    .issuer==("https://auth."+env.BASE_DOMAIN+"/realms/acq-test") and .bucket==$bucket and
    (.certificate|startswith("arn:aws:acm:us-east-2:"+env.AWS_ACCOUNT_ID+":certificate/")) and
    (.viewer|startswith("arn:aws:acm:us-east-1:"+env.AWS_ACCOUNT_ID+":certificate/")) and
    (.guardrail==("arn:aws:iam::"+env.AWS_ACCOUNT_ID+":policy/"+$prefix+"runtime-guardrail")) and
    all(.ready,.distribution,.task; type=="string" and length>0) and
    .data.table_names==(["journal","events","issuer_truth","registry","connections","assertion_replay"]|
      map({key:.,value:($prefix+gsub("_";"-"))})|from_entries) and
    .data as $d | ($d.table_names|keys)==($d.table_arns|keys) and all($d.table_names|keys[]; . as $k |
      $d.table_arns[$k]==("arn:aws:dynamodb:"+env.AWS_REGION+":"+env.AWS_ACCOUNT_ID+":table/"+$d.table_names[$k])))' "$1"
}

foundation_ready() {
  local table cert
  gateway_logging
  aws ssm get-parameter --name /acq-sim/test/foundation/v1 |
    jq -e '.Parameter|select(.Type=="String")|.Value|fromjson' > "$work/contract.new"
  validate_contract "$work/contract.new"
  if [[ -f $work/contract ]]; then cmp "$work/contract" "$work/contract.new"; else cp "$work/contract.new" "$work/contract"; fi
  aws ssm get-parameter --name /acq-sim/test/foundation/origin --with-decryption |
    jq -er '.Parameter|select(.Type=="SecureString")|.Value|select(test("^[a-zA-Z0-9]{48}$"))' > "$work/header.new"
  if [[ -f $work/header ]]; then cmp "$work/header" "$work/header.new"; else cp "$work/header.new" "$work/header"; fi
  jq -er '.certificate,.viewer' "$work/contract" > "$work/certs"
  while read -r cert; do
    aws acm describe-certificate --certificate-arn "$cert" --region "$(cut -d: -f4 <<< "$cert")" |
      jq -e --arg arn "$cert" '.Certificate|.CertificateArn==$arn and .DomainName==("*."+env.BASE_DOMAIN)
        and .Status=="ISSUED" and (.KeyAlgorithm|IN("RSA_2048","RSA-2048","EC_prime256v1"))'
  done < "$work/certs"
  jq -er '.data.table_names[]' "$work/contract" > "$work/tables"
  while read -r table; do
    aws dynamodb describe-table --table-name "$table" |
      jq -e --arg name "$table" --slurpfile c "$work/contract" '.Table|.TableStatus=="ACTIVE" and .TableName==$name
        and (.TableName!=$c[0].data.table_names.events or
          (.StreamSpecification.StreamEnabled==true and (.LatestStreamArn|type=="string" and length>0)
           and .LatestStreamArn==$c[0].data.event_stream_arn))'
  done < "$work/tables"
  aws s3api head-bucket --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID"
  aws s3api get-bucket-versioning --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID" |
    jq -e '.Status=="Enabled"'
  aws s3api get-public-access-block --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID" |
    jq -e '.PublicAccessBlockConfiguration | all(.BlockPublicAcls,.IgnorePublicAcls,.BlockPublicPolicy,.RestrictPublicBuckets; .==true)'
  aws s3api get-bucket-encryption --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID" |
    jq -e '.ServerSideEncryptionConfiguration.Rules[0].ApplyServerSideEncryptionByDefault.SSEAlgorithm=="AES256"'
  aws cloudfront get-distribution --id "$(jq -er .distribution "$work/contract")" |
    jq -e '.Distribution|.Status=="Deployed" and .DistributionConfig.Enabled==true and .DistributionConfig.Aliases.Items==["console."+env.BASE_DOMAIN]'
  keycloak_ready
  local issuer="https://auth.$BASE_DOMAIN/realms/acq-test"
  oidc_document "$issuer/.well-known/openid-configuration" |
    jq -es --arg i "$issuer" 'length==1 and (.[0]|.issuer==$i and .jwks_uri==($i+"/protocol/openid-connect/certs"))'
  oidc_document "$issuer/protocol/openid-connect/certs" |
    jq -es '
      def b64url: type=="string" and test("^[A-Za-z0-9_-]+$") and (length%4!=1);
      length==1 and (.[0].keys|type=="array" and any(.[];
        .kty=="RSA" and .use=="sig" and .alg=="RS256" and
        (.kid|type=="string" and test("\\S")) and
        (.n|b64url and length>=342) and (.e|b64url and length>=2)))'
}

oidc_document() {
  local response
  response=$(curl -q --silent --proto '=https' --max-redirs 0 --connect-timeout 5 \
    --max-time 15 --write-out $'\n%{http_code}' "$1") || return 1
  [[ ${response##*$'\n'} == 200 ]] || return 1
  printf '%s' "${response%$'\n'*}"
}

# Read-only exception for the Foundation teardown reviewer; never grant this
# permission in the opposite direction. No cross-state Terraform data source.
require_empty_application() {
  local key=env/test/application/terraform.tfstate
  state_api list-objects-v2 --prefix "$key" --no-paginate |
    jq -es --arg key "$key" 'length==1 and (.[0] | .IsTruncated==false and
      .NextToken==null and [.Contents[].Key]==[$key])'
  state_api get-object --key "$key" "$work/application.raw" |
    jq -e '.ServerSideEncryption|IN("AES256","aws:kms")'
  jq -es 'length==1 and (.[0] | .version==4 and (.lineage|type=="string" and length>0)
    and (.serial|type=="number" and .>=0) and (.resources|type=="array")
    and all(.resources[];.mode=="data" or (.mode=="managed" and .instances==[])))' "$work/application.raw"
  rm -f "$work/application.raw"
}

# Do not start partial Foundation destruction when S3 would reject DeleteBucket.
# Check only a planned deletion: an unprovisioned bucket needs no read permission.
require_empty_console() {
  local action
  [[ $OPERATION == TEARDOWN && $DELIVERY_GROUP == foundation ]]
  action=$(jq -er --arg bucket "$bucket" '
    [.resource_changes[] | select(.mode=="managed" and .address=="module.console.aws_s3_bucket.console"
      and .change.actions==["delete"])] |
    if length==0 then "skip"
    elif length==1 and .[0].change.before.bucket==$bucket then "check"
    else error("Unexpected console bucket") end' "$work/plan.json")
  if [[ $action == skip ]]; then return 0; fi
  [[ $action == check ]]
  # First page only. Fail closed on truncation, missing evidence or any history.
  stack_read s3api list-object-versions --bucket "$bucket" --expected-bucket-owner "$AWS_ACCOUNT_ID" --no-paginate |
    jq -es --arg bucket "$bucket" 'length==1 and (.[0] | .Name==$bucket and .IsTruncated==false and
      .NextToken==null and .NextKeyMarker==null and .NextVersionIdMarker==null and
      all(.Versions,.DeleteMarkers,.CommonPrefixes; .==null or .==[]))' ||
    { echo "Foundation stopped: cannot prove the console bucket has no versions or delete markers. Reconcile privately." >&3; return 1; }
}

# Only Foundation may create a bucket, and never adopt an existing one.
console_absent() {
  local owner
  owner=$(state_api get-bucket-acl | jq -er '.Owner.ID|select(test("^[a-f0-9]{64}$"))')
  aws s3api list-buckets --prefix "$bucket" --max-buckets 1000 --no-paginate |
    jq -es --arg owner "$owner" 'length==1 and (.[0]|.Owner.ID==$owner and .Buckets==[] and
      .ContinuationToken==null and .NextToken==null and (.IsTruncated//false)==false)'
}

# The same registry governs migration, refresh, INSTALL and TEARDOWN.
owned_plan() {
  local root
  case "$DELIVERY_GROUP" in
    application) root=stack ;;
    foundation) root=foundation ;;
    *) return 1 ;;
  esac
  terraform show -json "$work/review.tfplan" > "$work/plan.json" || return 1
  jq -e --slurpfile registry "$GITHUB_WORKSPACE/infra/terraform-stack/envs/$root/ownership.json" '
    $registry[0][env.DELIVERY_GROUP] as $addresses |
    ($addresses|type=="array" and length>0) and
    (.resource_changes|type=="array") and
    .errored!=true and .complete!=false and
    ((.deferred_changes//[])==[]) and
    all(.resource_changes[]?;
      (.mode=="data" and (.change.actions|IN(["read"],["no-op"]))) or
      (.mode=="managed" and .previous_address==null and .change.importing==null and
       ((.address|split("[")[0]) as $a | ($addresses|index($a))!=null) and
       (if env.OPERATION=="TEARDOWN" then .change.actions|IN(["delete"],["no-op"])
        else .change.actions|IN(["create"],["update"],["no-op"]) end)))' "$work/plan.json"
}
