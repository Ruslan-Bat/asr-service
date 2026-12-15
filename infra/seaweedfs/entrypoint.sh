#!/bin/sh
set -eu

if [ -z "${S3_ACCESS_KEY:-}" ] || [ -z "${S3_SECRET_KEY:-}" ]; then
    echo "ERROR: S3_ACCESS_KEY and S3_SECRET_KEY must be set" >&2
    exit 1
fi

S3_CONFIG_PATH="/tmp/s3_config.json"

cat > "${S3_CONFIG_PATH}" <<EOF
{
  "identities": [
    {
      "name": "asr",
      "credentials": [
        {
          "accessKey": "${S3_ACCESS_KEY}",
          "secretKey": "${S3_SECRET_KEY}"
        }
      ],
      "actions": [
        "Admin",
        "Read",
        "List",
        "Tagging",
        "Write"
      ]
    }
  ]
}
EOF

chmod 600 "${S3_CONFIG_PATH}"

exec weed server \
    -dir=/data \
    -ip=seaweedfs \
    -master.port=9333 \
    -master.volumeSizeLimitMB=1024 \
    -volume.port=8080 \
    -filer \
    -filer.port=8888 \
    -s3 \
    -s3.port=8333 \
    -s3.config="${S3_CONFIG_PATH}" \
    -s3.allowEmptyFolder=false \
    "$@"