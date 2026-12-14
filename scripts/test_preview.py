"""Read-only discovery for the unsaved test infrastructure diagnostic."""
import time
from datetime import datetime

from terraform_test_plan import (
    BUCKET, DOMAINS, OPTIONAL, REGION, SUPPLIED, UUID, PlanError, derived_inputs, input_name, matches, strict_json,
)


def check(ok, message):
    if not ok:
        raise PlanError(message)


def bind(env, binding):
    check(env["OPERATION"] == "PLAN" and env["GITHUB_JOB"] == "plan",
          "verified release and private custody required for APPLY")
    for field in sorted((SUPPLIED | OPTIONAL) - {"dns_zone_id", "base_domain", "legacy_state_bucket_names"}):
        if env.get(input_name(field)):
            raise PlanError("unexpected manual test binding: " + input_name(field))
    zone = env.get("DNS_ZONE_ID", "")
    check(matches(r"Z[A-Z0-9]{1,32}", zone), "missing or invalid DNS_ZONE_ID")
    derived = derived_inputs(env, binding)
    history = env.get("LEGACY_STATE_BUCKET_NAMES")
    excluded = strict_json(history) if history else None
    custody = env.get("PRIVATE_BUCKET")
    buckets = [binding["state_bucket"], derived["console_bucket_name"]]
    if custody:
        check(matches(BUCKET, custody), "invalid private custody binding")
        buckets.append(custody)
    check(len(set(buckets)) == len(buckets), "incompatible bucket bindings")
    if history:
        check(isinstance(excluded, list) and all(matches(BUCKET, v) and v not in buckets for v in excluded),
              "invalid historical exclusions")
    return dict(aws_region=REGION, aws_account_id=binding["account"], dns_zone_id=zone,
                base_domain=env["BASE_DOMAIN"], connections_ttl_attribute=derived["connections_ttl_attribute"])


def existing(snapshot, binding):
    subnets, certs, records = {}, [], []
    for resource in snapshot["resources"]:
        if resource["mode"] != "managed":
            continue
        kind, module = resource["type"], resource.get("module")
        for instance in resource["instances"]:
            attrs = instance["attributes"]
            if not module and kind == "aws_route53_record" and resource["name"] != "validation":
                label, _, rr = resource["name"].partition("_")
                host = label + "." + binding["base_domain"]
                check(label in DOMAINS and (rr == "a" or (label == "console" and rr == "aaaa"))
                      and attrs["name"].rstrip(".") == host and attrs["zone_id"] == binding["dns_zone_id"]
                      and attrs["type"] == rr.upper() and attrs["allow_overwrite"] is False,
                      "foreign DNS ownership")
                records.append([host, rr.upper(), attrs["alias"][0]["name"].rstrip(".")])
            if module == "module.network" and kind == "aws_subnet":
                index = instance["index_key"]
                check(type(index) is int and index in (0, 1)
                      and subnets.setdefault(index, attrs["availability_zone"]) == attrs["availability_zone"],
                      "ambiguous test subnet placement")
            if kind == "aws_acm_certificate":
                check(not module and resource["name"] == "test" and instance["index_key"] == 0
                      and attrs["domain_name"] == "*." + binding["base_domain"], "foreign certificate")
                certs.append(attrs["arn"])
    check(len(certs) <= 1 and len(subnets) == 2 and subnets[0] != subnets[1], "incomplete test foundation")
    return {"zones": [subnets[0], subnets[1]], "certs": certs, "records": sorted(records)}


def discover(read, inputs, state):
    base, zone = inputs["base_domain"], inputs["dns_zone_id"]
    hosted = read("route53", "get-hosted-zone", "--id", zone)["HostedZone"]
    check(hosted["Id"].split("/")[-1] == zone and hosted["Name"].rstrip(".") == base
          and hosted["Config"]["PrivateZone"] is False, "unexpected public DNS zone")
    records = read("route53", "list-resource-record-sets", "--hosted-zone-id", zone, "--no-paginate")
    hosts = {f"{name}.{base}" for name in DOMAINS}
    actual = [[r["Name"].lower().rstrip("."), r["Type"], r.get("AliasTarget", {}).get("DNSName", "").rstrip(".")]
              for r in records["ResourceRecordSets"] if r["Name"].lower().rstrip(".") in hosts]
    check(records["IsTruncated"] is False and not records.get("NextToken")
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
    listing = read("acm", "list-certificates", "--certificate-statuses", "ISSUED",
                   "--includes", "keyTypes=RSA_2048,EC_prime256v1", "--no-paginate")
    check(not listing.get("NextToken"), "incomplete certificate listing")
    candidates = []
    wildcard = "*." + base
    for summary in listing["CertificateSummaryList"]:
        if summary["DomainName"] != wildcard:
            continue
        arn = summary["CertificateArn"]
        check(matches(rf"arn:aws:acm:{REGION}:{inputs['aws_account_id']}:certificate/{UUID}", arn),
              "foreign certificate")
        cert = read("acm", "describe-certificate", "--certificate-arn", arn)["Certificate"]
        now = time.time()
        check(cert["CertificateArn"] == arn and cert["DomainName"] == wildcard
              and cert["Status"] == "ISSUED" and cert["Type"] == "AMAZON_ISSUED"
              and wildcard in cert["SubjectAlternativeNames"]
              and cert["KeyAlgorithm"] in ("RSA_2048", "EC_prime256v1")
              and datetime.fromisoformat(cert["NotBefore"]).timestamp() <= now
              and datetime.fromisoformat(cert["NotAfter"]).timestamp() > now + 86400,
              "unverified wildcard certificate")
        candidates.append(arn)
    owned = state and state["certs"]
    check(len(candidates) <= 1 and (not owned or owned == candidates), "ambiguous wildcard ownership")
    return inputs | {"availability_zones": chosen,
                     "existing_certificate": candidates[0] if candidates and not owned else None}


def validate_events(raw, fresh, status):
    counts = {"add": 0, "change": 0, "remove": 0}
    summaries = []
    for line in raw.splitlines():
        event = strict_json(line)
        kind = event["type"]
        check(kind not in ("resource_drift", "deferred_change", "action_invocation")
              and event.get("@level") != "error", "unsafe diagnostic result")
        if kind == "planned_change":
            action = event["change"]["action"]
            check(action in ("create", "read") or (not fresh and action == "update"),
                  "unsafe diagnostic action")
            if action != "read":
                counts["add" if action == "create" else "change"] += 1
        if kind == "change_summary":
            summaries.append(event["changes"])
    check(len(summaries) == 1 and all(summaries[0][key] == n for key, n in counts.items())
          and status == (2 if any(counts.values()) else 0) and (not fresh or counts["add"]),
          "incomplete diagnostic result")
    return counts
