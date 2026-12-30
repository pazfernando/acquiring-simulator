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
