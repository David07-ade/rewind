#!/usr/bin/env bash
# Kept for the old name: it now only refreshes the sample documents (see upload-samples.sh).
# It no longer stops the service or resets any data.
exec "$(dirname "$0")/upload-samples.sh" "$@"
