#!/usr/bin/env bash
# Build immutable amd64 release tags on OpenShift, without workstation emulation.
set -euo pipefail
component=${1:?usage: build-release.sh healthcare-agent|semantic-router|frontend RELEASE_TAG}
release_tag=${2:?release tag required}
namespace=${NAMESPACE:-triforce}
case "$component" in
  healthcare-agent) source_dir=services/healthcare-agent ;;
  semantic-router) source_dir=services/semantic-router ;;
  orchestrator) source_dir=services/orchestrator ;;
  frontend) source_dir=frontend ;;
  *) echo "Unsupported release component" >&2; exit 1 ;;
esac
build_name="${component}-release"
oc -n "$namespace" apply -f - <<EOF
apiVersion: image.openshift.io/v1
kind: ImageStream
metadata:
  name: $build_name
---
apiVersion: build.openshift.io/v1
kind: BuildConfig
metadata:
  name: $build_name
spec:
  source:
    type: Binary
    binary: {}
  strategy:
    type: Docker
    dockerStrategy:
      dockerfilePath: Containerfile
  output:
    to:
      kind: ImageStreamTag
      name: $build_name:$release_tag
  resources:
    requests: {cpu: 500m, memory: 1Gi}
    limits: {cpu: '2', memory: 4Gi}
EOF
# Exclude generated files, dependencies, credentials, and local tests from upload.
archive=$(mktemp "${TMPDIR:-/tmp}/triforce-build.XXXXXX")
trap 'rm -f "$archive"' EXIT
python3 - "$source_dir" "$archive" <<'PY'
import io, os, pathlib, sys, tarfile
root = pathlib.Path(sys.argv[1])
excluded = {'node_modules', 'dist', '.git', '__pycache__', '.pytest_cache', 'tests', 'target'}
with tarfile.open(sys.argv[2], 'w:gz', format=tarfile.GNU_FORMAT) as archive:
    for path in sorted(root.rglob('*')):
        relative = path.relative_to(root)
        if path.is_file() and not path.is_symlink() and not any(p in excluded or p.startswith('.env') for p in relative.parts):
            if str(relative) == 'Containerfile' and os.environ.get('RUNTIME_BASE_IMAGE'):
                continue
            archive.add(path, arcname=str(relative), recursive=False)
    if os.environ.get('RUNTIME_BASE_IMAGE'):
        # A code-only rebuild is safe only when requirements match the tested base.
        dockerfile = ('FROM --platform=linux/amd64 ' + os.environ['RUNTIME_BASE_IMAGE'] + '\n'
                      'WORKDIR /app\nCOPY requirements.txt /tmp/release-requirements.txt\n'
                      'RUN python3 -c "from pathlib import Path; assert Path(\'/tmp/release-requirements.txt\').read_bytes() == Path(\'/app/requirements.txt\').read_bytes(), \'Dependency requirements changed\'"\nCOPY *.py ./\n').encode()
        entry = tarfile.TarInfo('Containerfile')
        entry.size = len(dockerfile)
        archive.addfile(entry, io.BytesIO(dockerfile))
PY
oc -n "$namespace" start-build "$build_name" --from-archive="$archive" --follow --wait
