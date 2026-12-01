#!/usr/bin/env bash
# The test files CI gates on, each in its own pytest process (some suites leak global
# state into each other). Run locally with:  PYTHON=.venv/bin/python scripts/ci-tests.sh
#
# Not listed yet because they already failed before this list was introduced:
#   test_agent_lab, test_bunches, test_education, test_education_grading, test_main,
#   test_notebook_sdk, test_sql_dialect, test_trusted_tester, test_file_integration
#   (import error) and test_node1_esm / test_node5_esm2 / test_notebook_lang (collection
#   errors). test_notebook_workspace fails when run on its own. Add a file here once it passes.
set -uo pipefail
cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-python}"

TESTS=(
  tests/test_lan_server_features.py
  tests/test_model_containers.py
  tests/test_auto_update.py
  tests/test_oss_improvements.py
  tests/test_custom_models.py
  tests/test_model_io.py
  tests/test_model_registry.py
  tests/test_access_control.py
  tests/test_api_bridge_error_handling.py
  tests/test_data_crypto.py
  tests/test_evo2_view.py
  tests/test_external_api_v1.py
  tests/test_file_security.py
  tests/test_notebook_collab.py
  tests/test_pages_smoke.py
  tests/test_project_api_v1.py
  tests/test_stripe_webhook_signature.py
  tests/test_user_model_security.py
  tests/test_user_models_logic.py
)

failed=()
for file in "${TESTS[@]}"; do
  echo "::group::$file"
  "$PYTHON" -m pytest "$file" -q -p no:cacheprovider -W ignore
  code=$?
  echo "::endgroup::"
  # 5 = no tests collected
  if [[ $code -ne 0 && $code -ne 5 ]]; then failed+=("$file"); fi
done

if [[ ${#failed[@]} -gt 0 ]]; then
  printf 'FAILED: %s\n' "${failed[@]}"
  exit 1
fi
echo "All ${#TESTS[@]} test files passed."
