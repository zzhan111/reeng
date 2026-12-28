#!/usr/bin/env bash
# Run every test_*.py under core/ and adapters/ with unittest, each from its own directory (the tests put their
# siblings on sys.path relative to themselves). Fails when any file fails or when no test file is found.
set -uo pipefail
cd "$(dirname "$0")/../.."
python="${PYTHON:-python}"
mapfile -t files < <(find core adapters -name 'test_*.py' -not -path '*/__pycache__/*' | sort)
if [ "${#files[@]}" -eq 0 ]; then
  echo "no test files found" >&2
  exit 1
fi
failed=()
for f in "${files[@]}"; do
  echo "::group::$f"
  if (cd "$(dirname "$f")" && "$python" -m unittest -v "$(basename "$f" .py)"); then
    echo "::endgroup::"
  else
    echo "::endgroup::"
    echo "::error file=$f::unittest failed"
    failed+=("$f")
  fi
done
echo "${#files[@]} test files, ${#failed[@]} failed"
if [ "${#failed[@]}" -ne 0 ]; then
  printf '  %s\n' "${failed[@]}"
  exit 1
fi
