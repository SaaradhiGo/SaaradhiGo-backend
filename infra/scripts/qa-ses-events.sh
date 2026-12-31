#!/usr/bin/env bash
# Round 19: why SES events do (not) reach QA's backend, and the simulator proof.
#   usage: qa-ses-events.sh <region> check|send|report
#   check   SNS subscription state of the QA topic (endpoint path only), the configuration set's
#           event destinations, and 14 days of webhook log markers (counts only).
#   send / report   python manage.py qa_ses_simulator send|report on the QA server.
# Prints statuses and counts only, never an address.
set -euo pipefail
REGION="${1:?region}"; MODE="${2:-check}"
TOPIC_NAME=saaradhigo-qa-ses-events
case "$MODE" in
  check)
    arn=$(aws sns list-topics --region "$REGION" --query "Topics[?ends_with(TopicArn, ':$TOPIC_NAME')].TopicArn | [0]" --output text)
    echo "topic: ${arn##*:}"
    # shellcheck disable=SC2016  # backticks are JMESPath literals, not shell
    aws sns list-subscriptions-by-topic --region "$REGION" --topic-arn "$arn" \
      --query 'Subscriptions[].[Protocol, starts_with(SubscriptionArn, `arn:`) && `confirmed` || SubscriptionArn]' --output text \
      | sed 's/^/subscription: /' || echo "subscription: none"
    aws sns list-subscriptions-by-topic --region "$REGION" --topic-arn "$arn" --query 'Subscriptions[].Endpoint' --output text \
      | tr '\t' '\n' | sed -E 's#^https://[^/]+#endpoint path: #'
    # shellcheck disable=SC2016  # backticks are JMESPath literals, not shell
    aws sesv2 get-configuration-set-event-destinations --region "$REGION" --configuration-set-name saaradhigo-qa \
      --query 'EventDestinations[].[Name, Enabled, join(`,`, MatchingEventTypes)]' --output text | sed 's/^/destination: /'
    START=$(( ($(date +%s) - 14 * 86400) * 1000 ))
    for marker in '"ses_event type=delivery"' '"ses_event type=bounce"' '"ses_event type=complaint"' \
                  '"ses_sns_rejected"' '"notification_webhook_rejected provider=ses"' \
                  '"ses_sns_subscription_confirmed"' '"ses_sns_subscription_not_confirmed"' \
                  '"ses_sns_subscription_confirm_failed"' '"/notifications/webhooks/ses/"'; do
      n=$(aws logs filter-log-events --region "$REGION" --log-group-name /saaradhigo/qa --start-time "$START" \
            --filter-pattern "$marker" --query 'length(events)' --output text 2>/dev/null || echo "?")
      echo "log 14d $marker: $n"
    done
    ;;
  send|report)
    id=$(aws ec2 describe-instances --region "$REGION" \
      --filters Name=tag:Name,Values=saaradhigo-qa-server Name=instance-state-name,Values=running \
      --query 'Reservations[0].Instances[0].InstanceId' --output text)
    [ -n "$id" ] && [ "$id" != "None" ] || { echo "::error::No running QA server"; exit 1; }
    params="{\"commands\":[\"set -e\",\"cd /opt/saaradhigo\",\"docker compose run --rm --no-deps backend python manage.py qa_ses_simulator $MODE\"]}"
    cmd=$(aws ssm send-command --region "$REGION" --instance-ids "$id" --document-name AWS-RunShellScript \
      --parameters "$params" --timeout-seconds 300 --query Command.CommandId --output text)
    st=Pending
    for _ in $(seq 1 30); do
      sleep 10
      st=$(aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
        --query Status --output text 2>/dev/null || echo Pending)
      case "$st" in Pending|InProgress|Delayed) ;; *) break ;; esac
    done
    aws ssm get-command-invocation --region "$REGION" --command-id "$cmd" --instance-id "$id" \
      --query '[StandardOutputContent, StandardErrorContent]' --output text | grep -E 'ses simulator|rror' | tail -20 || true
    echo "ses simulator $MODE: $st"
    [ "$st" = "Success" ]
    ;;
  *) echo "mode must be check, send or report"; exit 2 ;;
esac
