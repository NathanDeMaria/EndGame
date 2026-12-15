provider "aws" {
  region = var.aws_region
}

locals {
  # The account's Batch stack owns the job queue and the data bucket, and
  # publishes both (see the data lookup below). Reading them from there rather
  # than re-declaring them here means there's nothing to keep in sync by hand,
  # and a rename over there fails this plan instead of a 8am job.
  batch          = jsondecode(data.aws_ssm_parameter.batch.insecure_value)
  job_queue_arn  = local.batch.job_queue_arn
  s3_bucket_name = local.batch.bucket

  # The ECR repository lives in the same stack (its `repos` module), so the
  # image comes from there too, rather than from an IMAGE_URL secret that had
  # to be kept equal to it by hand.
  image = "${local.batch.repo_urls[var.ecr_repository_name]}:${var.image_tag}"

  # ncaabb's `box_scores` command also pulls possessions/box scores, so it
  # stays its own command instead of going through the generic `games`
  # command that the rest use.
  #
  # nfl and ncaafb aren't here: their `games` pull is the first step of the
  # football chain below, and a second schedule for it would run it twice a
  # day.
  games_jobs = {
    mens    = ["box_scores", "mens", var.season_year]
    womens  = ["box_scores", "womens", var.season_year]
    nhl     = ["games", "nhl", var.season_year]
    wnba    = ["games", "wnba", var.wnba_season_year]
    ncaawvb = ["games", "ncaawvb", var.season_year]
  }

  # ncaawvb isn't here: ESPN carries no odds for college volleyball as of Sept 2026
  # and `odds_jobs` below turns every league in this list into one job per
  # horizon -- so adding it would buy three schedules, one of them hourly,
  # writing nothing but empty objects. See `_ODDS_LEAGUES` in
  # py-endgame-aws.
  odds_leagues = ["ncaabb", "nfl", "ncaafb", "nhl", "wnba"]

  # How far ahead each odds pull looks, and how often it runs.
  #
  # ESPN's scoreboard takes a range of days, so a horizon costs one request
  # per chunk rather than one per day -- which is what makes asking about
  # the whole season affordable at all. The three overlap on purpose,
  # because they answer different questions:
  #
  #   today   the only one that sees a line move in the hours before a
  #           game, so it's the one that runs hourly
  #   near    a fortnight out, once a day: a game gets a price the day it
  #           opens rather than the day it's played
  #   season  once a week, for lines posted months ahead -- most of the
  #           NFL's season is priced by September, and college football
  #           prices rivalry week and the bowls long before they're near
  #
  # `today` keeps the hours the single odds job has always run. The other
  # two go early, before it starts, so a day's first hourly snapshot has
  # the wider pulls behind it rather than racing them.
  odds_horizons = {
    today  = "cron(0 10-22 * * ? *)"
    near   = "cron(30 9 * * ? *)"
    season = "cron(0 8 ? * MON *)"
  }

  # One job per league per horizon. The horizon is in the job name (and in
  # the S3 key the job writes) because the three run on their own
  # schedules: two that landed in the same minute would otherwise write the
  # same object and one would quietly replace the other.
  odds_jobs = {
    for pair in setproduct(local.odds_leagues, keys(local.odds_horizons)) :
    "${pair[0]}-${pair[1]}" => {
      league  = pair[0]
      horizon = pair[1]
    }
  }

  # The football play-by-play pipeline, which is three commands that have to
  # run in order:
  #
  #   games                  writes seasons/{year}/{league}.pkl -- which games
  #                          exist and which are finished
  #   football_plays         reads that, pulls play-by-play for the finished
  #                          games it doesn't have yet, writes
  #                          plays/{league}/{year}/{week}.json.gz
  #   process_football_plays reads those, writes the parquet readers query
  #
  # Ordered by Batch's own `dependsOn` rather than by staggered schedules, so
  # a slow `games` delays the pull instead of racing it. See
  # modules/chained_jobs.
  #
  # Each league runs this chain twice over: whenever its games go final
  # (`football_intraday`, started by the finals watcher in finals_watcher.tf),
  # so a game's plays and EPA are in within minutes of its final, and once at
  # 8am (`football`), which also re-fetches the last 36 hours of games
  # (`--refresh_hours`). ESPN's feed for a game that just ended can still be
  # revised, and `football_plays` otherwise never asks for a stored game
  # again; 36 hours gives every game a morning re-read after the intraday
  # runs caught it. `--week` and `--refresh` stay manual knobs, for trying a
  # single week or re-fetching one ESPN revised.
  football_leagues = ["nfl", "ncaafb"]
}

# ------------------------------------------------------------------------------
# Batch Job Definition
# ------------------------------------------------------------------------------
# ------------------------------------------------------------------------------
# Scheduled Job Module(s)
# ------------------------------------------------------------------------------
module "daily_games" {
  source   = "./modules/scheduled_job"
  for_each = local.games_jobs

  job_name            = "daily-games-${each.key}"
  image               = local.image
  command             = each.value
  execution_role_arn  = aws_iam_role.batch_execution_role.arn
  job_role_arn        = aws_iam_role.batch_job_role.arn
  scheduler_role_arn  = aws_iam_role.scheduler_role.arn
  job_queue_arn       = local.job_queue_arn
  schedule_expression = var.schedule_expression
  schedule_timezone   = var.schedule_timezone
}

# The NCAABB play-by-play chain, one per league:
#
#   plays                     pulls each day of the last week not stored yet,
#                             starting with yesterday, to
#                             plays/ncaabb/{league}/{day}.json
#   process_basketball_plays  turns every raw day newer than its parquet into
#                             processed/basketball_plays/...
#
# Its own chain rather than steps after `box_scores`: `plays` asks ESPN for
# the day's games itself, so nothing orders it after the season pull. The
# look-back means a failed morning is picked up by the next one rather than
# lost (see `_play_days_to_pull`). November through April only -- out of
# season every run would store another empty day.
module "basketball" {
  source   = "./modules/chained_jobs"
  for_each = toset(["mens", "womens"])

  chain_name = "endgame-basketball-${each.key}"
  steps = [
    {
      name    = "basketball-plays-${each.key}"
      command = ["plays", each.key]
    },
    {
      name    = "process-basketball-plays-${each.key}"
      command = ["process_basketball_plays", each.key, var.season_year]
    },
  ]

  image               = local.image
  execution_role_arn  = aws_iam_role.batch_execution_role.arn
  job_role_arn        = aws_iam_role.batch_job_role.arn
  scheduler_role_arn  = aws_iam_role.scheduler_role.arn
  job_queue_arn       = local.job_queue_arn
  schedule_expression = "cron(0 8 * 11,12,1,2,3,4 ? *)"
  schedule_timezone   = var.schedule_timezone
  schedule_enabled    = true

  # `process_basketball_plays` lists and reads through pyarrow's
  # S3FileSystem, which resolves the region itself if nothing tells it -- the
  # same reason the football chains set it.
  environment_variables = [
    {
      name  = "AWS_REGION"
      value = var.aws_region
    },
  ]
}

# The basketball pulls again at 4:30, ahead of the 8am ones: cassandra's
# basketball player ratings run on their own at 5:00 off what these land, and
# its picks job bets a team's next game only once its last game is in them.
# By 4:30 the night's last finals, out west, are about three hours old. The
# 8am runs stay as they were, as a retry: `plays` pulls only days not stored
# yet, so after a good early run it pulls nothing, and `box_scores` only
# games it doesn't have, so it picks up one the early run found unfinished.
resource "aws_scheduler_schedule" "basketball_early" {
  for_each   = module.basketball
  name       = "endgame-basketball-${each.key}-early-schedule"
  group_name = "default"

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = var.basketball_early_schedule
  schedule_expression_timezone = var.schedule_timezone

  target {
    arn      = each.value.state_machine_arn
    role_arn = aws_iam_role.scheduler_role.arn

    input = jsonencode({})
  }
}

resource "aws_scheduler_schedule" "box_scores_early" {
  for_each   = toset(["mens", "womens"])
  name       = "daily-games-${each.key}-early-schedule"
  group_name = "default"

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = var.basketball_early_schedule
  schedule_expression_timezone = var.schedule_timezone

  target {
    arn      = "arn:aws:scheduler:::aws-sdk:batch:submitJob"
    role_arn = aws_iam_role.scheduler_role.arn

    input = jsonencode({
      JobName       = "daily-games-${each.key}-early-run"
      JobQueue      = local.job_queue_arn
      JobDefinition = module.daily_games[each.key].job_definition_arn
    })
  }
}

# The basketball pulls once more, hourly through the evening, so a game is in
# s3 within the hour of its final rather than at 4:30 the next morning:
# cassandra starts its player ratings off the last step (its
# `cassandra-ratings-after-finals-*`), and its picks run off those, so the
# next game's price is bought before it drifts toward ours overnight.
#
#   plays --recent       today's and yesterday's finished games whose
#                        play-by-play has landed (End Game at the final
#                        score), added to the stored day
#   process_basketball_plays  the days just written
#   box_scores --recent  the season, then the summary and possessions of each
#                        game whose stored play-by-play has landed and that
#                        ESPN has settled: final at the scoreboard's score,
#                        its summary's plays through End Game
#
# Every game is stored once and read again only by the morning runs, so the
# evening runs take a game only when ESPN is done with it; one that isn't is
# tried again next hour. The summary comes last on purpose: cassandra fits a
# game it has a summary for, from box-score possessions if its plays aren't
# there, and keeps that game's luck as first found. Stored after the plays
# and their processing, a summary always has them beside it, and the chain's
# last job -- the box scores -- is the one cassandra starts off. The 4:30
# runs still take everything, as before, and `plays` there now reads
# yesterday again even when the evening stored it, so a game the evening
# passed over is never lost.
#
# 1pm to 3am Central: women's finals run from about 1pm to past midnight, and
# in 2025-26 and 2026-27 so far six games of ~16,000 ended after 1am. Each run
# is a few minutes; with nothing new to store it writes no plays. Its last
# run is done well before 4:30, so it never overlaps the morning's
# `box_scores`, which rewrites the same season files.
module "basketball_intraday" {
  source   = "./modules/chained_jobs"
  for_each = toset(["mens", "womens"])

  chain_name = "endgame-basketball-intraday-${each.key}"
  steps = [
    {
      name    = "intraday-basketball-plays-${each.key}"
      command = ["plays", each.key, "--recent"]
    },
    {
      name    = "intraday-process-basketball-plays-${each.key}"
      command = ["process_basketball_plays", each.key, var.season_year]
    },
    {
      name    = "intraday-box-scores-${each.key}"
      command = ["box_scores", each.key, var.season_year, "--recent"]
    },
  ]

  image               = local.image
  execution_role_arn  = aws_iam_role.batch_execution_role.arn
  job_role_arn        = aws_iam_role.batch_job_role.arn
  scheduler_role_arn  = aws_iam_role.scheduler_role.arn
  job_queue_arn       = local.job_queue_arn
  schedule_expression = var.basketball_intraday_schedule
  schedule_timezone   = var.schedule_timezone
  schedule_enabled    = var.basketball_intraday_schedule_enabled

  # The same reason as the morning chain: `process_basketball_plays` reads
  # through pyarrow's S3FileSystem.
  environment_variables = [
    {
      name  = "AWS_REGION"
      value = var.aws_region
    },
  ]
}

# The football chains. One per league, each three jobs deep.
module "football" {
  source   = "./modules/chained_jobs"
  for_each = toset(local.football_leagues)

  chain_name = "endgame-football-${each.key}"
  steps = [
    {
      name    = "daily-games-${each.key}"
      command = ["games", each.key, var.season_year]
    },
    {
      name    = "football-plays-${each.key}"
      command = ["football_plays", each.key, var.season_year, "--refresh_hours=36"]
    },
    {
      name    = "process-football-plays-${each.key}"
      command = ["process_football_plays", each.key, var.season_year]
    },
  ]

  image              = local.image
  execution_role_arn = aws_iam_role.batch_execution_role.arn
  job_role_arn       = aws_iam_role.batch_job_role.arn
  scheduler_role_arn = aws_iam_role.scheduler_role.arn
  job_queue_arn      = local.job_queue_arn
  # The same 8am the other daily pulls run at. Nothing downstream needs its
  # own time any more.
  schedule_expression = var.schedule_expression
  schedule_timezone   = var.schedule_timezone
  # On. Both chains have been started by hand and watched through: the
  # dependants wait in PENDING for their dependency rather than for a clock,
  # `football_plays` skips the games it already has, and
  # `process_football_plays` writes the week's parquet.
  schedule_enabled = true

  # `process_football_plays` reads parquet through pyarrow's S3FileSystem,
  # which is the AWS SDK for C++ rather than botocore and resolves the
  # bucket's region itself if nothing tells it. Saying it outright removes a
  # request and a way for the job to fail that nothing else here shares.
  environment_variables = [
    {
      name  = "AWS_REGION"
      value = var.aws_region
    },
  ]
}

# The same chains, run when games go final, so a result's plays -- and
# cassandra's EPA after them -- don't wait for 8am. Their own job definitions
# and state machines, because the steps differ: `games` reads only the days
# the last twelve hours span (`--recent_hours`), off ESPN's date scoreboard --
# three to six requests for ncaafb rather than the season's 54, which is what
# lets the watcher start one of these every five minutes -- and the plays pull
# re-reads only the games that kicked off in those twelve hours.
#
# That re-read is what makes "within minutes" true. ESPN calls a game final
# before its play feed is finished: on 2026-10-31 a run stored Washington @
# Nebraska with no plays three minutes after its final, the game's own run
# then skipped it as already stored, and its EPA waited for 8am; 29 of the
# 69 games first stored that Saturday were a few plays short, Illinois @
# Maryland without its game-winning field goal. Each run re-reading the last
# twelve hours' finals picks up what the feed added since. It's cheap: the
# 8am run re-reads 301 games in five seconds, and `_merge_pulled` never lets
# an empty re-pull replace plays already stored.
#
# The finals watcher starts these (finals_watcher.tf). They used to run on the
# hour from noon to 2am, which had a final wait half an hour for its run on
# average -- an hour and a half in fact, since ESPN's CDN gave each hourly
# read the previous hour's scoreboard -- and ran fifteen times on days with
# no games at all. The schedule is kept, off, as the switch back: set
# `football_intraday_schedule_enabled` and the hourly runs return.
module "football_intraday" {
  source   = "./modules/chained_jobs"
  for_each = toset(local.football_leagues)

  chain_name = "endgame-football-intraday-${each.key}"
  steps = [
    {
      name    = "intraday-games-${each.key}"
      command = ["games", each.key, var.season_year, "--recent_hours", "12"]
    },
    {
      name    = "intraday-football-plays-${each.key}"
      command = ["football_plays", each.key, var.season_year, "--refresh_hours=12"]
    },
    {
      name    = "intraday-process-football-plays-${each.key}"
      command = ["process_football_plays", each.key, var.season_year]
    },
  ]

  image               = local.image
  execution_role_arn  = aws_iam_role.batch_execution_role.arn
  job_role_arn        = aws_iam_role.batch_job_role.arn
  scheduler_role_arn  = aws_iam_role.scheduler_role.arn
  job_queue_arn       = local.job_queue_arn
  schedule_expression = var.football_intraday_schedule
  schedule_timezone   = var.schedule_timezone
  schedule_enabled    = var.football_intraday_schedule_enabled

  environment_variables = [
    {
      name  = "AWS_REGION"
      value = var.aws_region
    },
  ]
}

module "odds" {
  source   = "./modules/scheduled_job"
  for_each = local.odds_jobs

  job_name            = "odds-${each.key}"
  image               = local.image
  command             = ["odds", each.value.league, "--horizon", each.value.horizon]
  execution_role_arn  = aws_iam_role.batch_execution_role.arn
  job_role_arn        = aws_iam_role.batch_job_role.arn
  scheduler_role_arn  = aws_iam_role.scheduler_role.arn
  job_queue_arn       = local.job_queue_arn
  schedule_expression = local.odds_horizons[each.value.horizon]
  schedule_timezone   = var.schedule_timezone
}

# ------------------------------------------------------------------------------
# IAM Roles for Batch
# ------------------------------------------------------------------------------

# Execution Role (Agent/Docker daemon permissions, e.g. pulling images)
resource "aws_iam_role" "batch_execution_role" {
  name = "endgame-batch-execution-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ecs-tasks.amazonaws.com"
        }
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "batch_execution_policy" {
  role       = aws_iam_role.batch_execution_role.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

# Job Role (Application code permissions)
resource "aws_iam_role" "batch_job_role" {
  name = "endgame-batch-job-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "ecs-tasks.amazonaws.com"
        }
      }
    ]
  })
}

# S3 Permissions for Job Role
resource "aws_iam_policy" "batch_job_s3_policy" {
  name        = "endgame-batch-job-s3-policy"
  description = "Policy allowing Batch Job to write to specific S3 bucket"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:PutObject",
          "s3:PutObjectAcl",
          "s3:GetObject",
          "s3:ListBucket"
        ]
        Resource = [
          "arn:aws:s3:::${local.s3_bucket_name}",
          "arn:aws:s3:::${local.s3_bucket_name}/*"
        ]
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "batch_job_s3_policy_attach" {
  role       = aws_iam_role.batch_job_role.name
  policy_arn = aws_iam_policy.batch_job_s3_policy.arn
}

# ------------------------------------------------------------------------------
# Data Lookups
# ------------------------------------------------------------------------------
# aws-batch-optimization, in this same account, publishes its non-sensitive
# outputs as one JSON parameter (its infra/ssm.tf) -- the queue, the bucket and
# the ECR repository URLs among them -- so this repo doesn't take them as
# variables at all, and doesn't need to know where that stack keeps its state.
data "aws_ssm_parameter" "batch" {
  name = var.shared_outputs_parameter
}

data "aws_caller_identity" "current" {}

data "aws_partition" "current" {}


# ------------------------------------------------------------------------------
# IAM Role for Scheduler
# ------------------------------------------------------------------------------
resource "aws_iam_role" "scheduler_role" {
  name = "endgame-scheduler-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "scheduler.amazonaws.com"
        }
      }
    ]
  })
}

resource "aws_iam_policy" "scheduler_policy" {
  name        = "endgame-scheduler-policy"
  description = "Policy allowing EventBridge Scheduler to submit Batch jobs and start chains"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = "batch:SubmitJob"
        Resource = [
          local.job_queue_arn,
          "arn:aws:batch:${var.aws_region}:${data.aws_caller_identity.current.account_id}:job-definition/*"
        ]
      },
      {
        Effect = "Allow"
        Action = "states:StartExecution"
        # By name pattern rather than by referencing the modules' outputs: the
        # chains take this role as an input, so reading their arns back here
        # would be a cycle.
        Resource = "arn:${data.aws_partition.current.partition}:states:${var.aws_region}:${data.aws_caller_identity.current.account_id}:stateMachine:${var.resource_name_prefix}-*"
      },
      {
        # The finals watcher's five-minute tick.
        Effect   = "Allow"
        Action   = "lambda:InvokeFunction"
        Resource = aws_lambda_function.finals_watcher.arn
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "scheduler_policy_attach" {
  role       = aws_iam_role.scheduler_role.name
  policy_arn = aws_iam_policy.scheduler_policy.arn
}

# ------------------------------------------------------------------------------
# Chain failure notifications
# ------------------------------------------------------------------------------
# A job that fails is emailed by aws-batch-optimization (its alerts.tf), which
# watches the whole shared queue for every app. That doesn't cover a chain that
# never submitted a job -- a throttled SubmitJob, a permissions change --
# which would otherwise be a silently skipped day: no Batch job means no Batch
# event. So this rule sends chain failures to the same topic.
#
# Note a job failing mid-chain still notifies once per job, not once: Batch
# marks the jobs waiting on it FAILED too, and the shared rule matches each.
resource "aws_cloudwatch_event_rule" "chain_failure" {
  name        = "endgame-chain-failure-rule"
  description = "Trigger notification when a job chain fails to submit its jobs"

  event_pattern = jsonencode({
    source      = ["aws.states"]
    detail-type = ["Step Functions Execution Status Change"]
    detail = {
      status = ["FAILED", "TIMED_OUT", "ABORTED"]
      stateMachineArn = [
        for chain in concat(
          values(module.football),
          values(module.football_intraday),
          values(module.basketball),
        ) :
        chain.state_machine_arn
      ]
    }
  })
}

resource "aws_cloudwatch_event_target" "chain_failure_sns" {
  rule      = aws_cloudwatch_event_rule.chain_failure.name
  target_id = "SendToSNS"
  arn       = local.batch.failure_topic_arn
}
