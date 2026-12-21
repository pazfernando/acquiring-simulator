"""Read-only discovery for full Test planning."""
import time
from datetime import datetime

from terraform_test_plan import (
    DOMAINS, REGION, UUID, PlanError, console_bucket, derived_inputs, matches, release_bucket,
)


def check(ok, message):
    if not ok:
        raise PlanError(message)


def basic_inputs(env, binding):
    zone = env.get("DNS_ZONE_ID", "")
    check(matches(r"Z[A-Z0-9]{1,32}", zone), "missing or invalid DNS_ZONE_ID")
    derived = derived_inputs(env, binding)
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
                check(resource["name"] in ("test", "viewer"), "foreign certificate address")
                region = REGION if resource["name"] == "test" else "us-east-1"
                check(not module and instance["index_key"] == 0 and attrs["domain_name"] == "*." + binding["base_domain"],
                      f"{role(region)} certificate: foreign managed address or primary name")
                check(matches(rf"arn:aws:acm:{region}:{binding['account']}:certificate/{UUID}", attrs["arn"]),
                      f"{role(region)} certificate: foreign managed ARN")
                certs.append(attrs["arn"])
    check(len(certs) <= 2 and len(set(subnets.values())) == len(subnets), "ambiguous test foundation")
    check(len(challenges) <= min(1, len(certs)), "incomplete wildcard validation ownership")
    return {"zones": [subnets.get(0), subnets.get(1)], "certs": certs, "records": sorted(records),
            "challenges": challenges}


def acm_read(read, action, region, *args):
    try:
        return read("acm", action, "--region", region, *args)
    except PlanError:
        raise PlanError(f"ACM {action} read failed") from None


def certificate_summaries(read, region):
    # Use CLI continuation tokens with the same page boundary on every read.
    continuation = ()
    tokens = set()
    while True:
        # Inventory must include incompatible wildcards; filter only after SAN matching.
        page = acm_read(read, "list-certificates", region, "--includes",
                        "keyTypes=RSA_1024,RSA_2048,RSA_3072,RSA_4096,EC_prime256v1,EC_secp384r1,EC_secp521r1",
                        "--max-items", "100", *continuation)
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


def discover(read, inputs, state, restrictions=None):
    base, zone = inputs["base_domain"], inputs["dns_zone_id"]
    hosted = read("route53", "get-hosted-zone", "--id", zone)["HostedZone"]
    check(hosted["Id"].split("/")[-1] == zone and hosted["Name"].rstrip(".") == base
          and hosted["Config"]["PrivateZone"] is False, "unexpected public DNS zone")
    # Let the CLI collect all pages, as in the pre-apply collision check.
    records = read("route53", "list-resource-record-sets", "--hosted-zone-id", zone)
    check(isinstance(records["ResourceRecordSets"], list) and records.get("IsTruncated", False) is False
          and not records.get("NextToken") and not any(field.startswith("NextRecord") for field in records),
          "incomplete DNS listing")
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
    check((not seen or seen == challenges)
          and all(row in (state or {}).get("records", []) for row in actual),
          "test DNS collision or incomplete listing")
    zones = sorted(z["ZoneName"] for z in read("ec2", "describe-availability-zones")["AvailabilityZones"]
                   if z["RegionName"] == REGION and z["State"] == "available"
                   and z["ZoneType"] == "availability-zone" and not z.get("Messages")
                   and z["OptInStatus"] in ("opt-in-not-required", "opted-in")
                   and matches(REGION + "[a-z]", z["ZoneName"]))
    pinned = state["zones"] if state else [None, None]
    available = iter(z for z in zones if z not in pinned)
    chosen = [next(available, None) if z is None else z for z in pinned]
    check(len(set(zones)) == len(zones) and len(set(chosen)) == 2 and set(chosen) <= set(zones),
          "two usable stable test zones required")
    owned = state["certs"] if state else []
    shared = []
    selected, evidence = {}, {}
    for region, key in ((REGION, "existing_certificate"), ("us-east-1", "viewer_certificate")):
        managed = [arn for arn in owned if arn.split(":")[3] == region]
        try:
            selected[key], evidence[key] = select_certificate(read, inputs, region, managed, challenges, shared,
                                                              restrictions)
        except PlanError as exc:
            raise PlanError(f"{role(region)} certificate: {exc}") from None
        except (KeyError, TypeError, AttributeError):
            raise PlanError(f"{role(region)} certificate: malformed ACM response") from None
    # A reused certificate's challenge is evidence even when DNS is missing.
    reused = None
    reused_keys = [key for key, arn in selected.items() if arn is not None]
    if len(reused_keys) == 1:
        challenge = evidence[reused_keys[0]]
        if challenge:
            name, value = challenge
            reused = [name, "CNAME", value]
        elif restrictions is not None:
            restrictions.append("missing external ACM challenge for mixed reuse")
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
    return inputs | selected | {"availability_zones": chosen, "external_validation": external,
                                "reused_challenge": reused}


def role(region):
    return "regional" if region == REGION else "viewer"


def describe(read, region, arn):
    cert = acm_read(read, "describe-certificate", region, "--certificate-arn", arn)["Certificate"]
    sans = cert["SubjectAlternativeNames"]
    check(cert["CertificateArn"] == arn and isinstance(cert["DomainName"], str) and cert["DomainName"],
          "ACM identity mismatch")
    check(isinstance(sans, list) and sans and all(isinstance(n, str) and n for n in sans), "invalid SAN list")
    return cert, {name.lower() for name in sans}


def compatible(cert):
    check(cert.get("Type") == "AMAZON_ISSUED", "unsupported certificate type")
    check(cert.get("KeyAlgorithm") in ("RSA_2048", "RSA-2048", "EC_prime256v1"), "unsupported key algorithm")
    check(isinstance(cert.get("Status"), str) and cert["Status"].strip(), "invalid ACM status")


def wildcard_challenge(cert, wildcard):
    options = cert.get("DomainValidationOptions", [])
    check(isinstance(options, list), "invalid ACM challenge list")
    options = [v for v in options if v["DomainName"].lower() == wildcard]
    check(len(options) <= 1, "ambiguous ACM challenge")
    if not options or "ResourceRecord" not in options[0]:
        return None, False
    record = options[0]["ResourceRecord"]
    check(record.get("Type") == "CNAME", "incompatible ACM challenge type")
    name, value = record["Name"].lower().removesuffix("."), record["Value"].removesuffix(".")
    check(name.startswith("_") and name.partition(".")[2] == wildcard[2:] and value.strip(),
          "invalid ACM challenge record")
    return [name, value], options[0].get("ValidationStatus") == "SUCCESS"


def select_certificate(read, inputs, region, owned, challenges, shared, restrictions=None):
    base = inputs["base_domain"]
    candidates = []
    challenge = None
    wildcard = "*." + base
    for summary in certificate_summaries(read, region):
        primary = summary["DomainName"].lower()
        names = summary.get("SubjectAlternativeNameSummaries")
        check(primary and (names is None or isinstance(names, list) and all(isinstance(n, str) and n for n in names)),
              "invalid certificate SAN summary")
        advertised = primary == wildcard or any(n.lower() == wildcard for n in names or [])
        if not advertised and names and summary.get("HasAdditionalSubjectAlternativeNames") is False:
            continue
        arn = summary["CertificateArn"]
        check(matches(rf"arn:aws:acm:{region}:{inputs['aws_account_id']}:certificate/{UUID}", arn),
              "foreign certificate ARN")
        cert, sans = describe(read, region, arn)
        check(cert["DomainName"].lower() == primary, "primary name mismatch")
        if wildcard not in sans:
            check(not advertised, "advertised wildcard missing from full SAN list")
            continue
        candidates.append(cert)
    check(len(candidates) <= 1, "ambiguous wildcard ownership")
    check(not owned or owned == [c["CertificateArn"] for c in candidates],
          "managed wildcard ownership mismatch or missing certificate")
    if candidates:
        cert, = candidates
        arn = cert["CertificateArn"]
        check(cert.get("Type") == "AMAZON_ISSUED", "unsupported certificate type")
        if arn in owned:
            check(cert["DomainName"].lower() == wildcard, "unexpected managed wildcard identity")
        challenge, successful = wildcard_challenge(cert, wildcard)
        if challenge:
            check((not challenges or challenges == [challenge]) and (not shared or challenge == shared[0]),
                  "conflicting ACM challenge")
            shared.append(challenge)
        if restrictions is not None:
            try:
                compatible(cert)
                if not owned:
                    issued(cert)
                    check(not challenge or successful, "unsuccessful external ACM challenge")
            except PlanError as exc:
                restrictions.append(f"{role(region)} certificate: {exc}")
        return (None if owned else arn), challenge
    return None, None


def issued(cert):
    check(cert["Status"] != "EXPIRED", "expired")
    check(cert["Status"] == "ISSUED", "not issued")
    try:
        start, end = (datetime.fromisoformat(cert[k]) for k in ("NotBefore", "NotAfter"))
        check(start.tzinfo and end.tzinfo, "invalid validity timestamps")
        now = time.time()
        check(start.timestamp() <= now, "not yet valid")
        check(now < end.timestamp(), "expired")
    except (KeyError, TypeError, ValueError, OverflowError):
        raise PlanError("malformed ACM evidence or validity") from None


def ready_certificates(read, inputs, outputs=None, owned=(), *, bound_arns=None):
    """Check external reuse, applied outputs, or the same ARNs after handoff digest verification."""
    wildcard = "*." + inputs["base_domain"]
    for region, key, output in ((REGION, "existing_certificate", "test_certificate_arn"),
                                ("us-east-1", "viewer_certificate", "viewer_certificate_arn")):
        try:
            if bound_arns is not None:
                arn = bound_arns[output]
            elif outputs is None and not inputs[key]:
                managed = [arn for arn in owned if arn.split(":")[3] == region]
                if not managed:
                    continue
                arn, = managed
            else:
                arn = inputs[key] if outputs is None else outputs[output]["value"]
                check(arn == inputs[key] if inputs[key] else arn in owned, "unexpected certificate ARN")
            check(matches(rf"arn:aws:acm:{region}:{inputs['aws_account_id']}:certificate/{UUID}", arn),
                  "unexpected certificate ARN")
            cert, sans = describe(read, region, arn)
            check(wildcard in sans, "wildcard missing from full SAN list")
            check(bound_arns is not None or inputs[key] or cert["DomainName"].lower() == wildcard,
                  "unexpected managed wildcard identity")
            compatible(cert)
            if bound_arns is None and outputs is None and not inputs[key]:
                continue  # Terraform owns managed issuance, not key compatibility.
            issued(cert)
            if bound_arns is None and inputs[key]:
                mixed = bool(inputs["existing_certificate"]) != bool(inputs["viewer_certificate"])
                challenge, successful = wildcard_challenge(cert, wildcard)
                if mixed or challenge:
                    check(successful, "missing or unsuccessful external ACM challenge")
                if mixed:
                    check(inputs["reused_challenge"] == [challenge[0], "CNAME", challenge[1]],
                          "external ACM challenge changed")
        except PlanError as exc:
            raise PlanError(f"{role(region)} certificate not ready: {exc}") from None
        except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
            raise PlanError(f"{role(region)} certificate not ready: malformed ACM evidence or validity") from None
