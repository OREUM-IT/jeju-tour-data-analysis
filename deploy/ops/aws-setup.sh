#!/usr/bin/env bash
# Run ONCE in AWS CloudShell (browser, signed in as the account owner) — not on the Lightsail server.
#   bash aws-setup.sh --email you@example.com [--region ap-northeast-2] [--bucket NAME] [--new-key]
# Creates (idempotent):
#   - S3 bucket: private, SSE-S3, versioning (an overwrite keeps the old version 30 days), lifecycle:
#       daily/ 8 days · weekly/ 36 days · pre-change/ 31 days · keys/ kept
#   - SNS topic oreumit-ops-alerts + email subscription (confirm the mail AWS sends)
#   - IAM user oreumit-ops-lightsail: s3:PutObject on the bucket and sns:Publish on the topic ONLY
#     (the server cannot list, read or delete backups)
#   - one access key for that user (printed once; --new-key makes another and lists old ones to delete)
# Prints the values `ops.py configure` asks for. docs/37-ops-backup-alerts.md
set -euo pipefail
region=ap-northeast-2; email=""; bucket=""; new_key=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --email) email="$2"; shift 2 ;;
    --region) region="$2"; shift 2 ;;
    --bucket) bucket="$2"; shift 2 ;;
    --new-key) new_key=1; shift ;;
    *) echo "알 수 없는 인자: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$email" ]] || { echo '사용법: bash aws-setup.sh --email 알림받을주소 [--region ap-northeast-2]' >&2; exit 2; }
# CloudShell 은 콘솔의 지금 리전을 AWS_REGION 으로 미리 정해 둔다 — AWS_REGION 이 AWS_DEFAULT_REGION 보다 앞서므로 둘 다 바꾼다
# (2026-12-01: AWS_DEFAULT_REGION 만 바꿔 SNS 주제가 콘솔 리전 us-east-1 에 만들어졌다)
export AWS_REGION="$region" AWS_DEFAULT_REGION="$region"
account=$(aws sts get-caller-identity --query Account --output text)
bucket=${bucket:-oreumit-backup-$account-$region}
user=oreumit-ops-lightsail
topic_name=oreumit-ops-alerts

echo "== S3 버킷 $bucket"
if ! aws s3api head-bucket --bucket "$bucket" 2>/dev/null; then
  if [[ "$region" == us-east-1 ]]; then aws s3api create-bucket --bucket "$bucket" >/dev/null
  else aws s3api create-bucket --bucket "$bucket" --create-bucket-configuration "LocationConstraint=$region" >/dev/null; fi
fi
loc=$(aws s3api get-bucket-location --bucket "$bucket" --query LocationConstraint --output text)
[[ "$loc" == None || "$loc" == null ]] && loc=us-east-1
if [[ "$loc" != "$region" ]]; then
  echo "버킷 $bucket 은 $loc 리전에 있습니다 (요청 $region). 서버 설정의 AWS 리전에 $loc 를 넣으세요." >&2
fi
aws s3api put-public-access-block --bucket "$bucket" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-encryption --bucket "$bucket" --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-bucket-versioning --bucket "$bucket" --versioning-configuration Status=Enabled
aws s3api put-bucket-lifecycle-configuration --bucket "$bucket" --lifecycle-configuration '{"Rules":[
 {"ID":"daily","Status":"Enabled","Filter":{"Prefix":"daily/"},"Expiration":{"Days":8},"NoncurrentVersionExpiration":{"NoncurrentDays":30}},
 {"ID":"weekly","Status":"Enabled","Filter":{"Prefix":"weekly/"},"Expiration":{"Days":36},"NoncurrentVersionExpiration":{"NoncurrentDays":30}},
 {"ID":"pre-change","Status":"Enabled","Filter":{"Prefix":"pre-change/"},"Expiration":{"Days":31},"NoncurrentVersionExpiration":{"NoncurrentDays":30}},
 {"ID":"keys-old-versions","Status":"Enabled","Filter":{"Prefix":"keys/"},"NoncurrentVersionExpiration":{"NoncurrentDays":365}},
 {"ID":"abort-mpu","Status":"Enabled","Filter":{"Prefix":""},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":1}}]}'

echo "== SNS 주제 $topic_name → $email"
topic=$(aws sns create-topic --name "$topic_name" --query TopicArn --output text)
subs=$(aws sns list-subscriptions-by-topic --topic-arn "$topic" --query "Subscriptions[?Endpoint=='$email'].SubscriptionArn" --output text)
if [[ -z "$subs" || "$subs" == None ]]; then
  aws sns subscribe --topic-arn "$topic" --protocol email --notification-endpoint "$email" >/dev/null
  echo "   $email 로 온 「AWS Notification - Subscription Confirmation」 메일의 Confirm subscription 을 눌러 주세요."
else
  echo "   구독: $subs (PendingConfirmation 이면 메일의 확인 링크를 누르세요)"
fi

echo "== IAM 사용자 $user (쓰기 전용)"
aws iam get-user --user-name "$user" >/dev/null 2>&1 || aws iam create-user --user-name "$user" >/dev/null
policy=$(cat <<JSON
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":"s3:PutObject","Resource":"arn:aws:s3:::$bucket/*"},
 {"Effect":"Allow","Action":"sns:Publish","Resource":"$topic"}]}
JSON
)
aws iam put-user-policy --user-name "$user" --policy-name oreumit-ops-write-only --policy-document "$policy"

keys=$(aws iam list-access-keys --user-name "$user" --query 'AccessKeyMetadata[].AccessKeyId' --output text)
echo
echo "===== ops.py configure 에 넣을 값 ====="
echo "AWS 리전:      ${loc:-$region}"
echo "S3 버킷 이름:  $bucket"
echo "SNS 주제 ARN:  $topic"
if [[ -z "$keys" || "$keys" == None || "$new_key" == 1 ]]; then
  read -r kid ksec < <(aws iam create-access-key --user-name "$user" --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)
  echo "Access key ID: $kid"
  echo "Secret access key: $ksec"
  echo "(Secret 은 지금 한 번만 보입니다. Lightsail 의 ops.py configure 에 바로 붙여 넣고, 채팅·메모에 남기지 마세요.)"
  [[ -n "$keys" && "$keys" != None ]] && echo "이전 키 $keys 는 서버를 새 키로 바꾼 뒤: aws iam delete-access-key --user-name $user --access-key-id <ID>"
else
  echo "Access key ID: $keys (이미 있음 — Secret 은 다시 볼 수 없습니다. 잃어버렸으면 --new-key)"
fi
