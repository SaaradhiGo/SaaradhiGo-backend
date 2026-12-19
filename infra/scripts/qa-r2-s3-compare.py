"""Before the old Cloudflare R2 QA storage is deleted (owner, 18 Dec): list the account's R2 buckets,
then compare saaradhigo-qa-media and saaradhigo-qa-kyc object by object with the S3 buckets of the
same names (key, size, MD5 ETag where both sides have one). With --copy-missing, copy every missing or
different object from R2 to S3 (server-side encrypted) and compare again. Never deletes anything.

Prints bucket names, counts and byte totals only: object keys can carry user ids, and this repo's
Actions logs are public. Credentials come from the environment (R2_ACCOUNT_ID, R2_ACCESS_KEY_ID,
R2_SECRET_ACCESS_KEY; AWS from the QA OIDC role).
"""
import argparse
import os
import sys

import boto3
from botocore.config import Config

BUCKETS = ('saaradhigo-qa-media', 'saaradhigo-qa-kyc')


def r2_client():
    return boto3.client(
        's3', region_name='auto',
        endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ['R2_ACCESS_KEY_ID'],
        aws_secret_access_key=os.environ['R2_SECRET_ACCESS_KEY'],
        config=Config(signature_version='s3v4', retries={'max_attempts': 5}))


def listing(client, bucket):
    """{key: (size, etag)} for every object; None if the bucket cannot be listed."""
    out = {}
    try:
        for page in client.get_paginator('list_objects_v2').paginate(Bucket=bucket):
            for o in page.get('Contents', []):
                out[o['Key']] = (o['Size'], o.get('ETag', '').strip('"'))
    except client.exceptions.NoSuchBucket:
        return None
    return out


def compare(r2, s3):
    missing = [k for k in r2 if k not in s3]
    size_diff = [k for k in r2 if k in s3 and r2[k][0] != s3[k][0]]
    # A plain (non-multipart) ETag is the object's MD5 on both R2 and S3 (SSE-S3); a '-' ETag is not.
    md5_pairs = [k for k in r2 if k in s3 and '-' not in r2[k][1] and '-' not in s3[k][1]]
    md5_diff = [k for k in md5_pairs if r2[k][1] != s3[k][1] and k not in size_diff]
    return missing, size_diff, md5_pairs, md5_diff


def report(bucket, r2, s3):
    missing, size_diff, md5_pairs, md5_diff = compare(r2, s3)
    print(f'{bucket}: R2 {len(r2)} objects / {sum(v[0] for v in r2.values())} bytes; '
          f'S3 {len(s3)} objects / {sum(v[0] for v in s3.values())} bytes')
    print(f'{bucket}: missing in S3 {len(missing)}, size differs {len(size_diff)}, '
          f'MD5 compared {len(md5_pairs)}, MD5 differs {len(md5_diff)}, only in S3 {len([k for k in s3 if k not in r2])}')
    return missing + size_diff + md5_diff


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--copy-missing', action='store_true')
    args = ap.parse_args()
    r2c, s3c = r2_client(), boto3.client('s3', region_name=os.environ.get('AWS_REGION', 'ap-south-1'))

    names = [b['Name'] for b in r2c.list_buckets().get('Buckets', [])]
    ours = [n for n in names if n.lower().startswith('saaradhigo')]
    print(f'R2 account buckets: {len(names)}')
    print('  SaaradhiGo: ' + (', '.join(ours) or 'none'))
    print('  other products (left alone): ' + (', '.join(n for n in names if n not in ours) or 'none'))

    bad = False
    for bucket in BUCKETS:
        r2 = listing(r2c, bucket)
        if r2 is None:
            print(f'{bucket}: not on R2 (nothing to compare)')
            continue
        s3 = listing(s3c, bucket) or {}
        todo = report(bucket, r2, s3)
        if todo and args.copy_missing:
            extra = {'ServerSideEncryption': 'AES256'}
            for key in todo:
                obj = r2c.get_object(Bucket=bucket, Key=key)
                put = dict(extra, Bucket=bucket, Key=key, Body=obj['Body'].read())
                if obj.get('ContentType'):
                    put['ContentType'] = obj['ContentType']
                s3c.put_object(**put)
            print(f'{bucket}: copied {len(todo)} object(s) from R2 to S3; comparing again')
            todo = report(bucket, r2, listing(s3c, bucket) or {})
        bad = bad or bool(todo)
    print('RESULT: ' + ('NOT EQUAL - S3 is missing or differs' if bad else 'every R2 object is in S3'))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
