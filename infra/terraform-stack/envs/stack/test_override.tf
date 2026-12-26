# The private test module never constructs deployment trust.
variable "github_oidc_subject" {
  default = "unused-by-test"
}

resource "aws_route53_record" "console_a" {
  allow_overwrite = false
}

resource "aws_route53_record" "console_aaaa" {
  allow_overwrite = false
}

resource "aws_route53_record" "auth_a" {
  allow_overwrite = false
}

resource "aws_route53_record" "ws_a" {
  allow_overwrite = false
}

resource "aws_route53_record" "api_a" {
  allow_overwrite = false
}

resource "aws_route53_record" "acl_a" {
  allow_overwrite = false
}

resource "aws_route53_record" "processor_a" {
  allow_overwrite = false
}
