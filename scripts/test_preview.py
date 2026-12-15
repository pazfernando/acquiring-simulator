"""Read-only discovery for the unsaved test infrastructure diagnostic."""
import time
from datetime import datetime

from terraform_test_plan import (
    DOMAINS, OPTIONAL, REGION, SUPPLIED, UUID, PlanError, console_bucket, derived_inputs, input_name, matches, release_bucket, strict_json,
)


def check(ok, message):
    if not ok:
        raise PlanError(message)


def bind(env, binding):
    check(env["OPERATION"] == "PLAN" and env["GITHUB_JOB"] == "plan",
          "verified release and private custody required for APPLY")
    return basic_inputs(env, binding)


def basic_inputs(env, binding):
    for field in sorted((SUPPLIED | OPTIONAL) - {"dns_zone_id", "base_domain"}):
        if env.get(input_name(field)):
            raise PlanError("unexpected manual test binding: " + input_name(field))
    zone = env.get("DNS_ZONE_ID", "")
    check(matches(r"Z[A-Z0-9]{1,32}", zone), "missing or invalid DNS_ZONE_ID")
    derived = derived_inputs(env, binding)
    check(not env.get("PRIVATE_BUCKET"), "manual custody forbidden")
    check_exclusions(binding)
    return dict(aws_region=REGION, aws_account_id=binding["account"], dns_zone_id=zone,
                base_domain=env["BASE_DOMAIN"], connections_ttl_attribute=derived["connections_ttl_attribute"])


def check_exclusions(binding, exclusions=()):
    buckets = [binding["state_bucket"], console_bucket(binding), release_bucket(binding), *exclusions]
    check(len(set(buckets)) == len(buckets), "incompatible bucket bindings")


def existing(snapshot, binding):
    subnets, certs, records = {}, [], []
    challenges = []
    for resource in snapshot["resources"]:
        if resource["mode"] != "managed":
            continue
        kind, module = resource["type"], resource.get("module")
        for instance in resource["instances"]:
            attrs = instance["attributes"]
            if kind == "aws_route53_record" and resource["name"] == "validation":
                name = attrs["name"].lower().rstrip(".")
                check(not module and instance["index_key"] == 0 and attrs["type"] == "CNAME"
                      and attrs["zone_id"] == binding["dns_zone_id"] and attrs["allow_overwrite"] is False
                      and name.startswith("_") and name.partition(".")[2] == binding["base_domain"]
                      and len(attrs["records"]) == 1, "foreign wildcard validation record")
                challenges.append([name, attrs["records"][0].rstrip(".")])
            if not module and kind == "aws_route53_record" and resource["name"] != "validation":
                label, _, rr = resource["name"].partition("_")
                host = label + "." + binding["base_domain"]
                check(label in DOMAINS and (rr == "a" or (label == "console" and rr == "aaaa"))
                      and attrs["name"].rstrip(".") == host and attrs["zone_id"] == binding["dns_zone_id"]
                      and attrs["type"] == rr.upper() and attrs["allow_overwrite"] is False,
                      "foreign DNS ownership")
                check(len(attrs["alias"]) == 1 and not attrs.get("set_identifier"), "ambiguous DNS alias")
                alias = attrs["alias"][0]
                records.append([host, rr.upper(), alias["name"].rstrip("."), alias["zone_id"],
                                alias["evaluate_target_health"]])
            if module == "module.network" and kind == "aws_subnet":
                index = instance["index_key"]
                check(type(index) is int and index in (0, 1)
                      and subnets.setdefault(index, attrs["availability_zone"]) == attrs["availability_zone"],
                      "ambiguous test subnet placement")
            if kind == "aws_acm_certificate":
                check(not module and resource["name"] in ("test", "viewer") and instance["index_key"] == 0
                      and attrs["domain_name"] == "*." + binding["base_domain"], "foreign certificate")
                region = REGION if resource["name"] == "test" else "us-east-1"
                check(matches(rf"arn:aws:acm:{region}:{binding['account']}:certificate/{UUID}", attrs["arn"]),
                      "foreign managed certificate")
                certs.append(attrs["arn"])
    check(len(certs) <= 2 and len(subnets) == 2 and subnets[0] != subnets[1], "incomplete test foundation")
    check(len(challenges) <= min(1, len(certs)), "incomplete wildcard validation ownership")
    return {"zones": [subnets[0], subnets[1]], "certs": certs, "records": sorted(records),
            "challenges": challenges}


def certificate_summaries(read, region):
    # Use CLI continuation tokens with the same page boundary on every read.
    continuation = ()
    tokens = set()
    while True:
        page = read("acm", "list-certificates", "--region", region,
                    "--includes", "keyTypes=RSA_2048,EC_prime256v1", "--max-items", "100", *continuation)
        summaries = page["CertificateSummaryList"]
        check(isinstance(summaries, list), "invalid certificate listing")
        yield from summaries
        token = page.get("NextToken")
        if token is None:
            check(not page.get("IsTruncated"), "incomplete certificate listing")
            return
        check(isinstance(token, str) and token.strip() and token not in tokens and len(tokens) < 100,
              "incomplete certificate listing")
        tokens.add(token)
        continuation = ("--starting-token", token)


def discover(read, inputs, state):
    base, zone = inputs["base_domain"], inputs["dns_zone_id"]
    hosted = read("route53", "get-hosted-zone", "--id", zone)["HostedZone"]
    check(hosted["Id"].split("/")[-1] == zone and hosted["Name"].rstrip(".") == base
          and hosted["Config"]["PrivateZone"] is False, "unexpected public DNS zone")
    records = read("route53", "list-resource-record-sets", "--hosted-zone-id", zone, "--no-paginate")
    hosts = {f"{name}.{base}" for name in DOMAINS}
    actual = []
    challenges = state.get("challenges", []) if state else []
    seen = []
    for record in records["ResourceRecordSets"]:
        name = record["Name"].lower().rstrip(".")
        if name in hosts:
            alias = record.get("AliasTarget", {})
            check(not record.get("SetIdentifier") and alias, "test DNS collision")
            actual.append([name, record["Type"], alias["DNSName"].rstrip("."), alias["HostedZoneId"],
                           alias["EvaluateTargetHealth"]])
        if challenges and name == challenges[0][0]:
            check(record["Type"] == "CNAME" and not record.get("SetIdentifier")
                  and len(record["ResourceRecords"]) == 1, "unexpected wildcard validation record")
            seen.append([name, record["ResourceRecords"][0]["Value"].rstrip(".")])
    check(records["IsTruncated"] is False and not records.get("NextToken")
          and seen == challenges
          and sorted(actual) == (state.get("records", []) if state else []),
          "test DNS collision or incomplete listing")
    zones = sorted(z["ZoneName"] for z in read("ec2", "describe-availability-zones")["AvailabilityZones"]
                   if z["RegionName"] == REGION and z["State"] == "available"
                   and z["ZoneType"] == "availability-zone" and not z.get("Messages")
                   and z["OptInStatus"] in ("opt-in-not-required", "opted-in")
                   and matches(REGION + "[a-z]", z["ZoneName"]))
    chosen = state["zones"] if state else zones[:2]
    check(len(set(zones)) == len(zones) and len(set(chosen)) == 2 and set(chosen) <= set(zones),
          "two usable stable test zones required")
    owned = state["certs"] if state else []
    shared = []
    selected = {}
    for region, key in ((REGION, "existing_certificate"), ("us-east-1", "viewer_certificate")):
        managed = [arn for arn in owned if arn.split(":")[3] == region]
        selected[key] = select_certificate(read, inputs, region, managed, challenges, shared)
    external = None
    if None in selected.values() and not challenges:
        for challenge in shared:
            name, value = challenge
            matches_dns = [rr for rr in records["ResourceRecordSets"] if rr["Name"].lower().rstrip(".") == name]
            if matches_dns:
                check(len(matches_dns) == 1 and matches_dns[0]["Type"] == "CNAME"
                      and not matches_dns[0].get("SetIdentifier") and len(matches_dns[0]["ResourceRecords"]) == 1
                      and matches_dns[0]["ResourceRecords"][0]["Value"].rstrip(".") == value,
                      "conflicting shared validation record")
                external = challenge
        check(not owned or external, "missing validation ownership")
    return inputs | selected | {"availability_zones": chosen, "external_validation": external}


def select_certificate(read, inputs, region, owned, challenges, shared):
    base = inputs["base_domain"]
    candidates = []
    wildcard = "*." + base
    for summary in certificate_summaries(read, region):
        primary = summary["DomainName"].lower()
        names = summary.get("SubjectAlternativeNameSummaries")
        check(names is None or isinstance(names, list), "invalid certificate SAN summary")
        advertised = primary == wildcard or any(n.lower() == wildcard for n in names or [])
        if not advertised and names and summary.get("HasAdditionalSubjectAlternativeNames") is False:
            continue
        arn = summary["CertificateArn"]
        check(matches(rf"arn:aws:acm:{region}:{inputs['aws_account_id']}:certificate/{UUID}", arn),
              "foreign certificate")
        cert = read("acm", "describe-certificate", "--region", region, "--certificate-arn", arn)["Certificate"]
        sans = cert["SubjectAlternativeNames"]
        check(cert["CertificateArn"] == arn and cert["DomainName"].lower() == primary
              and isinstance(sans, list) and sans, "unverified certificate identity")
        if wildcard not in {name.lower() for name in sans}:
            check(not advertised, "unverified wildcard certificate")
            continue
        now = time.time()
        check(cert["Status"] == "ISSUED" and cert["Type"] == "AMAZON_ISSUED"
              and cert["KeyAlgorithm"] in ("RSA_2048", "EC_prime256v1")
              and datetime.fromisoformat(cert["NotBefore"]).timestamp() <= now
              and datetime.fromisoformat(cert["NotAfter"]).timestamp() > now + 86400,
              "unverified wildcard certificate")
        candidates.append(arn)
        if arn in owned:
            check(primary == wildcard, "unexpected managed wildcard identity")
        validation = [v["ResourceRecord"] for v in cert.get("DomainValidationOptions", [])
                      if v["DomainName"].lower() == wildcard and v["ValidationStatus"] == "SUCCESS"
                      and "ResourceRecord" in v]
        if validation or arn in owned:
            check(len(validation) == 1 and validation[0]["Type"] == "CNAME", "unverified ACM challenge")
            challenge = [validation[0]["Name"].lower().rstrip("."), validation[0]["Value"].rstrip(".")]
            check(challenge[0].startswith("_") and challenge[0].partition(".")[2] == base
                  and (not challenges or challenges == [challenge]) and (not shared or challenge == shared[0]),
                  "unverified ACM challenge")
            shared.append(challenge)
    check(len(candidates) <= 1 and (not owned or owned == candidates), "ambiguous wildcard ownership")
    return candidates[0] if candidates and not owned else None


def validate_events(raw, fresh, status):
    counts = {"add": 0, "change": 0, "remove": 0}
    summaries = []
    for line in raw.splitlines():
        event = strict_json(line)
        kind = event["type"]
        check(kind not in ("resource_drift", "deferred_change", "action_invocation")
              and event.get("@level") != "error", "unsafe diagnostic result")
        if kind == "planned_change":
            change = event["change"]
            markers = {"previous_resource", "previous_address", "importing"}
            check(markers.isdisjoint(change) and markers.isdisjoint(event),
                  "diagnostic migration refused")
            action = change["action"]
            check(action in ("create", "read") or (not fresh and action == "update"),
                  "unsafe diagnostic action")
            if action != "read":
                counts["add" if action == "create" else "change"] += 1
        if kind == "change_summary":
            summary = event["changes"]
            check(summary.get("operation") == "plan"
                  and all(type(value) is int and value == 0 for key, value in summary.items()
                          if key not in counts and key != "operation"), "unsafe diagnostic summary")
            summaries.append(summary)
    check(len(summaries) == 1 and all(type(summaries[0].get(key)) is int and summaries[0][key] == n
                                    for key, n in counts.items())
          and status == (2 if any(counts.values()) else 0) and (not fresh or counts["add"]),
          "incomplete diagnostic result")
    return counts
