#!/usr/bin/env bash
# Run one shell command on an EC2 instance through AWS Systems Manager, wait for
# it to finish, print its output, and fail if it failed.
#
# Usage: ssm_run.sh INSTANCE_ID 'command' [timeout-seconds]
# Needs AWS credentials in the environment (aws-actions/configure-aws-credentials)
# and jq. The command runs as root via the AWS-RunShellScript document.
set -euo pipefail

instance="${1:?instance id required}"
command="${2:?command required}"
timeout="${3:-600}"

command_id="$(aws ssm send-command \
    --instance-ids "$instance" \
    --document-name AWS-RunShellScript \
    --comment "GitHub Actions ${GITHUB_WORKFLOW:-manual} ${GITHUB_RUN_ID:-}" \
    --timeout-seconds "$timeout" \
    --parameters "$(jq -cn --arg c "$command" '{commands: [$c], executionTimeout: ["'"$timeout"'"]}')" \
    --query 'Command.CommandId' --output text)"
echo "SSM command $command_id sent to $instance"

status=Pending
for _ in $(seq 1 $((timeout / 5 + 6))); do
    sleep 5
    status="$(aws ssm get-command-invocation \
        --command-id "$command_id" --instance-id "$instance" \
        --query Status --output text 2>/dev/null || echo Pending)"
    case "$status" in
        Success|Cancelled|TimedOut|Failed) break ;;
    esac
done

aws ssm get-command-invocation --command-id "$command_id" --instance-id "$instance" \
    --query '[StandardOutputContent, StandardErrorContent]' --output text || true
echo "SSM command status: $status"
[ "$status" = "Success" ]
