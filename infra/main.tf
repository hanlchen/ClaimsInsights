# One server, one PostgreSQL database, sign-in and alerts for one week. Han runs plan, apply and destroy.
# State stays in a local file that git ignores.

terraform {
  required_version = ">= 1.11"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region  = "us-east-2"
  profile = "claims-admin"
  default_tags {
    tags = { project = "claims-insights" }
  }
}

variable "my_ip" {
  type        = string
  description = "Han's own internet address. Only it may open SSH."
  validation {
    condition     = can(cidrhost("${var.my_ip}/32", 0))
    error_message = "Give one IPv4 address, such as 203.0.113.7."
  }
}

variable "alert_email" {
  type        = string
  description = "Where alerts go."
}

variable "ssh_public_key" {
  type        = string
  description = "The public half of an SSH key made for this server."
}

variable "db_password" {
  type        = string
  sensitive   = true
  ephemeral   = true # never written to the plan or the state
  description = "Password of the database owner. Typed when asked."
}

variable "sign_in_name" {
  type        = string
  description = "First part of the sign-in web address. Must be unique in the region."
}

locals {
  name  = "claims-insights"
  model = "qwen.qwen3-235b-a22b-2507-v1:0"
  # Lightsail servers live in this private range. It reaches the default VPC after `aws lightsail peer-vpc`.
  lightsail_range = "172.26.0.0/16"
  page            = "https://${replace(aws_lightsail_static_ip.app.ip_address, ".", "-")}.sslip.io"
}

# ---------- the server ----------

resource "aws_lightsail_key_pair" "app" {
  name       = local.name
  public_key = var.ssh_public_key
}

resource "aws_lightsail_instance" "app" {
  name              = "${local.name}-server" # Lightsail names are shared by keys, servers and addresses
  availability_zone = "us-east-2a"
  blueprint_id      = "ubuntu_24_04"
  bundle_id         = "small_3_0" # 2 GB, $12 a month
  key_pair_name     = aws_lightsail_key_pair.app.name
}

resource "aws_lightsail_static_ip" "app" {
  name = "${local.name}-address"
}

resource "aws_lightsail_static_ip_attachment" "app" {
  static_ip_name = aws_lightsail_static_ip.app.name
  instance_name  = aws_lightsail_instance.app.name
}

resource "aws_lightsail_instance_public_ports" "app" {
  instance_name = aws_lightsail_instance.app.name
  dynamic "port_info" {
    for_each = [80, 443]
    content {
      protocol  = "tcp"
      from_port = port_info.value
      to_port   = port_info.value
    }
  }
  port_info {
    protocol  = "tcp"
    from_port = 22
    to_port   = 22
    cidrs     = ["${var.my_ip}/32"]
  }
}

# ---------- the database: not reachable from the internet ----------

data "aws_vpc" "default" {
  default = true
}

resource "aws_security_group" "db" {
  name        = "${local.name}-db"
  description = "PostgreSQL, from the Lightsail server only"
  vpc_id      = data.aws_vpc.default.id
}

resource "aws_vpc_security_group_ingress_rule" "db" {
  security_group_id = aws_security_group.db.id
  cidr_ipv4         = "${aws_lightsail_instance.app.private_ip_address}/32"
  ip_protocol       = "tcp"
  from_port         = 5432
  to_port           = 5432
}

resource "aws_db_instance" "claims" {
  identifier              = local.name
  engine                  = "postgres"
  engine_version          = "17"
  instance_class          = "db.t4g.micro"
  allocated_storage       = 20
  storage_type            = "gp3"
  storage_encrypted       = true
  db_name                 = "claims"
  username                = "claims_owner"
  password_wo             = var.db_password
  password_wo_version     = 1
  publicly_accessible     = false
  vpc_security_group_ids  = [aws_security_group.db.id]
  backup_retention_period = 1
  # Nothing may stay behind and cost money after the week. The claims can be rebuilt, and the run log is saved first.
  skip_final_snapshot      = true
  delete_automated_backups = true
}

# ---------- what the server may do in AWS ----------

resource "aws_iam_user" "app" {
  name = local.name # Han makes its key by hand, so the key is never in the state
}

resource "aws_iam_user_policy" "app" {
  name = "one-model-and-health"
  user = aws_iam_user.app.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "bedrock:InvokeModel"
        Resource = "arn:aws:bedrock:us-east-2::foundation-model/${local.model}"
      },
      {
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*" # this action has no resource to name, so the condition limits it
        Condition = { StringEquals = { "cloudwatch:namespace" = "ClaimsInsights" } }
      },
    ]
  })
}

# ---------- sign-in, by invitation ----------

resource "aws_cognito_user_pool" "people" {
  name                     = local.name
  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  admin_create_user_config {
    allow_admin_create_user_only = true # nobody can sign up on their own
    # The standard email puts a full stop right after the password, which people then copy.
    invite_message_template {
      email_subject = "Your invitation to Claims Insights"
      email_message = "You can now ask questions in Claims Insights, a demo with made-up healthcare data.<br><br>Page: ${local.page}<br><br>Sign in with: {username}<br><br>First password (works for 3 days):<br><br><b>{####}</b><br><br>You will choose your own password after that."
      sms_message   = "Claims Insights: {username} {####}"
    }
  }
  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = false
    temporary_password_validity_days = 3
  }
}

resource "aws_cognito_user_pool_domain" "people" {
  domain                = var.sign_in_name
  user_pool_id          = aws_cognito_user_pool.people.id
  managed_login_version = 2 # the older screens ignore prompt=login, so signing out would not ask for the password again
}

resource "aws_cognito_managed_login_branding" "page" {
  user_pool_id                = aws_cognito_user_pool.people.id
  client_id                   = aws_cognito_user_pool_client.page.id
  use_cognito_provided_values = true
}

resource "aws_cognito_user_pool_client" "page" {
  name                                 = local.name
  user_pool_id                         = aws_cognito_user_pool.people.id
  generate_secret                      = true
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  supported_identity_providers         = ["COGNITO"]
  callback_urls                        = ["${local.page}/oauth2callback"]
}

# ---------- alerts ----------

resource "aws_sns_topic" "alerts" {
  name = "${local.name}-alerts"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# The server runs claims-health every 5 minutes and sends 1 when all is well, 0 when not. Silence means the server is down.
resource "aws_cloudwatch_metric_alarm" "health" {
  alarm_name          = "${local.name}-not-healthy"
  alarm_description   = "Claims Insights is down, or a health check fails. Open the Monitoring page."
  namespace           = "ClaimsInsights"
  metric_name         = "Healthy"
  statistic           = "Minimum"
  period              = 300
  evaluation_periods  = 3
  comparison_operator = "LessThanThreshold"
  threshold           = 1
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}

resource "aws_budgets_budget" "week" {
  name         = local.name
  budget_type  = "COST"
  limit_amount = "10"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"
  cost_filter {
    name   = "Service"
    values = ["Amazon Lightsail", "Amazon Relational Database Service"]
  }
  cost_types {
    include_credit = false # otherwise it stays silent while credit pays
  }
  dynamic "notification" {
    for_each = [50, 100]
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      notification_type          = "ACTUAL"
      subscriber_email_addresses = [var.alert_email]
    }
  }
}

output "page" {
  value = local.page
}

output "database_host" {
  value = aws_db_instance.claims.address
}

output "sign_in_settings" {
  value = "https://cognito-idp.us-east-2.amazonaws.com/${aws_cognito_user_pool.people.id}/.well-known/openid-configuration"
}
