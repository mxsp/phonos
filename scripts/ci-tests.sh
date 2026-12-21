#!/usr/bin/env bash
# The test files CI gates on, each in its own pytest process (some suites leak global
# state into each other). Run locally with:  PYTHON=.venv/bin/python scripts/ci-tests.sh
#
# Every test file in tests/ belongs here. test_node1_esm skips itself when PyTorch is missing.
set -uo pipefail
cd "$(dirname "$0")/.."
PYTHON="${PYTHON:-python}"

TESTS=(
  tests/test_lan_server_features.py
  tests/test_model_containers.py
  tests/test_install_nvidia_step.py
  tests/test_container_manager.py
  tests/test_redis_bootstrap.py
  tests/test_dependencies.py
  tests/test_model_library_more.py
  tests/test_ollama_engine.py
  tests/test_local_databases.py
  tests/test_databases_offline.py
  tests/test_nim_hosted_post.py
  tests/test_server_views.py
  tests/test_auto_update.py
  tests/test_usage_limits.py
  tests/test_selfhosted_limits.py
  tests/test_launch_port.py
  tests/test_disk_space.py
  tests/test_model_licenses.py
  tests/test_legal_pages.py
  tests/test_oss_improvements.py
  tests/test_custom_models.py
  tests/test_custom_output.py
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
  tests/test_research_registry.py
  tests/test_project_api_v1.py
  tests/test_stripe_webhook_signature.py
  tests/test_user_model_security.py
  tests/test_user_models_logic.py
  tests/test_agent_lab.py
  tests/test_agent_cowork.py
  tests/test_databases_v2.py
  tests/test_model_hardware_safety.py
  tests/test_agent_platform.py
  tests/test_agent_harness.py
  tests/test_agent_artifact_tools.py
  tests/test_agent_workbench.py
  tests/test_agent_longhorizon.py
  tests/test_agent_notebook.py
  tests/test_agent_analysis.py
  tests/test_agent_browser.py
  tests/test_agent_sandbox.py
  tests/test_agent_vision.py
  tests/test_agent_models_and_tools.py
  tests/test_graph_policy.py
  tests/test_graph_prompt.py
  tests/test_agent_model_routing.py
  tests/test_cellgemma_studio.py
  tests/test_bunches.py
  tests/test_education.py
  tests/test_education_grading.py
  tests/test_file_integration.py
  tests/test_file_performance.py
  tests/test_main.py
  tests/test_node1_esm.py
  tests/test_notebook_lang.py
  tests/test_notebook_sdk.py
  tests/test_notebook_workspace.py
  tests/test_sql_dialect.py
  tests/test_trusted_tester.py
  tests/test_endpoint_regressions.py
  tests/test_inprocess_runner.py
  tests/test_duplicate_card_and_routing.py
  tests/test_user_model_aliases.py
  tests/test_job_status_sync.py
  tests/test_startup_recovery.py
  tests/test_remote_workers.py
  tests/test_remote_links.py
  tests/test_cloud_workers.py
  tests/test_cloud_pool.py
  tests/test_fyrefly_cloud.py
  tests/test_ffc_costs.py
  tests/test_ondemand.py
  tests/test_agent_crispr.py
  tests/test_alphagenome_and_af3.py
  tests/test_cellgemma_jobs.py
  tests/test_visualizer_workbench.py
  tests/test_viewer_navigation.py
  tests/test_agent_subagent_compose.py
  tests/test_agent_scientific_teams.py
  tests/test_simple_tasks.py
  tests/test_agent_harness_hardening.py
  tests/test_fyrefly_hardening.py
  tests/test_pandora_upgrades.py
  tests/test_agent_helios.py
  tests/test_pandora_leases.py
  tests/test_phase4_5_workbenches_intelligence.py
)

failed=()
if command -v node >/dev/null 2>&1; then
  node --test tests/analytics.test.cjs || failed+=("tests/analytics.test.cjs")
  node --test tests/workbenches_parsers.test.cjs || failed+=("tests/workbenches_parsers.test.cjs")
fi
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
