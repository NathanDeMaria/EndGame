variable "aws_region" {
  description = "AWS region to deploy resources into"
  type        = string
}

variable "ecr_repository_name" {
  description = <<-EOT
    The ECR repository the jobs run from and the image workflow pushes to.

    Owned by aws-batch-optimization's `repos` module, not by this stack --
    named here so the job definitions can look its URL up in that stack's
    state, and so the image role's policy can be scoped to it rather than to
    every repository in the account.
  EOT
  type        = string
  default     = "endgame"
}

variable "shared_outputs_parameter" {
  description = "SSM parameter aws-batch-optimization publishes its outputs to, read for the queue, the bucket and the ECR repository"
  type        = string
  default     = "/batch/shared-outputs"
}

variable "image_tag" {
  description = "The tag of the container image to use"
  type        = string
  default     = "latest"
}

variable "season_year" {
  description = <<-EOT
    The season to pull, for the leagues whose season is named for the year it
    starts in: ncaabb, nfl, ncaafb, nhl and ncaawvb. Bump it once a year,
    around August, when football, hockey and volleyball start up and the
    previous ncaabb season is long finished.

    ncaawvb's season is over inside the year it starts -- August to a
    championship before Christmas -- but it's named for that year and starts
    in August, so it rolls over with this one rather than needing its own.

    This used to be derived from `timestamp()`, which meant the deployed year
    depended on the day of the apply rather than on anything in git: the same
    commit planned in July and in August produced different job definitions,
    with no change in between. Committing the year keeps applies
    deterministic, which is what makes it safe for CI to apply on merge.
  EOT
  type        = string
  default     = "2026"
}

variable "wnba_season_year" {
  description = <<-EOT
    The WNBA season to pull. Separate from `season_year` because the WNBA is
    the one league whose season sits inside a single calendar year (May to
    October), so it rolls over in the spring rather than in August.
  EOT
  type        = string
  default     = "2026"
}

variable "schedule_expression" {
  description = "The cron expression for the schedule"
  type        = string
  default     = "cron(0 8 * * ? *)"
}

variable "basketball_early_schedule" {
  description = <<-EOT
    When the basketball pulls (the play-by-play chain and the box scores) run
    early, ahead of their 8am runs, so cassandra's 5am player ratings have the
    night's games. November through April, the months the chain runs.
  EOT
  type        = string
  default     = "cron(30 4 * 11,12,1,2,3,4 ? *)"
}

variable "basketball_intraday_schedule" {
  description = <<-EOT
    When the evening basketball chains run: on the hour from 1pm to 3am
    Central, November through April, so a game is stored within the hour of
    its final. The 4:30 runs (`basketball_early_schedule`) follow.
  EOT
  type        = string
  default     = "cron(0 0-3,13-23 * 11,12,1,2,3,4 ? *)"
}

variable "basketball_intraday_schedule_enabled" {
  description = <<-EOT
    Whether the evening basketball chains run on their own. Off leaves them
    deployed to start by hand, and basketball back on the morning runs alone.
  EOT
  type        = bool
  default     = true
}

variable "football_intraday_schedule" {
  description = <<-EOT
    When the intraday football chains ran on the clock, before the finals
    watcher started them: on the hour from noon to 2am, the hours college and
    NFL games end in. Only used while `football_intraday_schedule_enabled` is
    on.
  EOT
  type        = string
  default     = "cron(0 0-2,12-23 * * ? *)"
}

variable "football_intraday_schedule_enabled" {
  description = <<-EOT
    Whether the intraday football chains also run hourly. Off: the finals
    watcher starts them as games end. The way back if the watcher has to be
    turned off -- turn this on with `finals_watcher_enabled` off.
  EOT
  type        = bool
  default     = false
}

variable "finals_watcher_enabled" {
  description = <<-EOT
    Whether the finals watcher's five-minute tick fires. Off leaves the
    Lambda in place, to invoke by hand, and starts nothing on its own.
  EOT
  type        = bool
  default     = true
}

variable "schedule_timezone" {
  description = "The timezone for the schedule"
  type        = string
  default     = "America/Chicago"
}

# ------------------------------------------------------------------------------
# CI OIDC roles (oidc.tf)
# ------------------------------------------------------------------------------

variable "github_repository" {
  description = "owner/repo allowed to assume the CI roles"
  type        = string
  default     = "NathanDeMaria/EndGame"
}

variable "github_owner_id" {
  description = <<-EOT
    Numeric ID of the GitHub account owning the repository.

    GitHub issues OIDC subjects in an immutable, ID-qualified form --
    `repo:OWNER@OWNER_ID/REPO@REPO_ID:...` -- rather than by name, so the trust
    policy has to match on IDs. Matching on names alone silently never matches
    and every assume fails with a generic "Not authorized".

      gh api users/NathanDeMaria --jq .id
  EOT
  type        = number
  default     = 5595197
}

variable "github_repository_id" {
  description = <<-EOT
    Numeric ID of the repository. See github_owner_id.

      gh api repos/NathanDeMaria/EndGame --jq .id
  EOT
  type        = number
  default     = 125161304
}

variable "create_oidc_provider" {
  description = <<-EOT
    Create the GitHub Actions OIDC provider. Defaults false, like
    aws-batch-optimization: IAM permits exactly one provider per URL per
    account, and invisible-string creates the one in this account. If this
    account ever has none, set this true here and false there.
  EOT
  type        = bool
  default     = false
}

variable "state_bucket" {
  description = "Bucket holding terraform state. Plan needs write access for the lock file."
  type        = string
  default     = "nathan-terraform"
}

variable "state_key_prefix" {
  description = <<-EOT
    Key prefix within the state bucket that CI may lock and write. Matches the
    `key` in versions.tf; the trailing `*` in the policy covers the `.tflock`
    object `use_lockfile` writes beside it.
  EOT
  type        = string
  default     = "jobs/terraform.tfstate"
}

variable "resource_name_prefix" {
  description = "Prefix for the IAM this stack creates. Scopes the apply role's IAM permissions."
  type        = string
  default     = "endgame"
}
