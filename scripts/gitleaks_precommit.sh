#!/bin/sh
# Pre-commit secret scan of the staged diff. Same engine and config as the CI
# gate (.github/workflows/otari-secret-scan.yml and .gitleaks.toml), so the
# hook and the pipeline cannot disagree about what is a secret.
#
# Fails closed when gitleaks is missing: a commit that skips the scan because a
# tool is not installed is exactly the hole the hook exists to close. The
# version and checksum are pinned in the workflow file.
if ! command -v gitleaks > /dev/null 2>&1; then
    echo "gitleaks is not on PATH. Install the version pinned in .github/workflows/otari-secret-scan.yml (version + sha256 there), then commit again." >&2
    exit 1
fi
exec gitleaks git --pre-commit --redact --staged --no-banner --config .gitleaks.toml
