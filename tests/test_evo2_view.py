"""Tests for the Evo2 output view model (phonos_app.helpers.evo2_view).

The module is dependency-free, so it is loaded directly rather than through the
Flask app (same approach as test_model_io.py).
"""
from __future__ import annotations

import importlib.util
import math
import os

import pytest

_MODULE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    'phonos_app', 'helpers', 'evo2_view.py',
)
_spec = importlib.util.spec_from_file_location('phonos_evo2_view_under_test', _MODULE_PATH)
evo2_view = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(evo2_view)
build = evo2_view.build_evo2_view


def test_generated_only_response_keeps_seed_separate():
    view = build({'sequence': 'TTGACC', 'sampled_probs': [0.9, 0.2, 0.5, 0.6, 0.1, 0.95]}, 'aaatt')
    assert view['seed'] == 'AAATT'
    assert view['generated'] == 'TTGACC'
    assert view['stats']['total_length'] == 11
    assert view['stats']['generated']['gc_pct'] == 50.0


def test_seed_repeated_in_front_is_stripped():
    view = build({'sequence': 'ATGCCCGGG', 'sampled_probs': None}, 'ATG')
    assert view['generated'] == 'CCCGGG'
    assert view['has_probs'] is False
    assert view['lowest'] == []


def test_logprobs_are_converted_and_clamped_to_generated_length():
    view = build({'sequence': 'ACG', 'logprobs': [-0.1, -2.0, -0.5, -0.3]}, '')
    assert view['probs'] == [round(math.exp(-0.1), 4), round(math.exp(-2.0), 4), round(math.exp(-0.5), 4)]


def test_low_probability_stats_and_lowest_positions_are_one_based_over_seed_plus_generated():
    view = build({'sequence': 'ACGT', 'sampled_probs': [0.9, 0.1, 0.45, 0.8]}, 'TT')
    stats = view['stats']
    assert stats['low_count'] == 2
    assert stats['low_pct'] == 50.0
    first = view['lowest'][0]
    assert first == {'position': 4, 'base': 'C', 'prob': 10.0, 'before': 'TTA', 'after': 'GT'}


def test_longest_homopolymer_position():
    view = build({'sequence': 'ACCCCGT', 'sampled_probs': []}, 'GG')
    assert view['stats']['longest_run'] == {'length': 4, 'base': 'C', 'position': 4}


@pytest.mark.parametrize('result', [None, {}, {'sequence': ''}, 'not a dict'])
def test_unusable_results_return_none(result):
    assert build(result, 'ACGT') is None


def test_non_numeric_probabilities_are_ignored():
    view = build({'sequence': 'ACGT', 'sampled_probs': [0.5, 'x', 0.2, 0.1]}, '')
    assert view['has_probs'] is False


def test_unscored_c58_like_biophysics_timing_and_orfs():
    seed = 'AAATGAGAGGTGAGGAGTGTGAGGTAA'
    gen = 'GTGAGGATAGTGAGGTGGGTGA'
    view = build(
        {'sequence': gen, 'sampled_probs': [], 'elapsed_ms': 2084},
        seed,
        metadata={
            'model_name': 'Arc Evo 2',
            'custom_params': {'num_tokens': 22, 'temperature': 0.7, 'top_k': 3, 'top_p': 0.0, 'enable_sampled_probs': True},
        },
    )
    assert view['has_probs'] is False
    assert view['model_label'] == 'Arc Evo 2'
    assert view['stats']['seed_length'] == 27
    assert view['stats']['generated_length'] == 22
    assert view['stats']['total_length'] == 49
    assert view['stats']['elapsed_label'] == '2.08 s'
    assert view['stats']['bases_per_sec'] == pytest.approx(10.6, abs=0.1)
    assert view['stats']['gc_delta_pp'] == pytest.approx(10.1, abs=0.1)

    bio = view['biophysics']
    assert bio['distinct_bases'] == 3  # no C in generated
    assert bio['cpg_count'] == 0
    assert bio['cpg_oe'] is None
    assert bio['gc_skew'] == 1.0
    assert bio['tm_method'] == 'basic'
    assert bio['tm_c'] == pytest.approx(56.7, abs=0.1)
    assert 1.3 < bio['entropy'] < 1.5
    assert bio['mw_label'].endswith('kDa')

    # Frame +3 partial ORF from pos 3..47 crosses the junction
    orfs = view['orfs']['items']
    assert any(o['frame'] == '+3' and o['start'] == 3 and o['end'] == 47 and not o['complete'] and o['touches_generated'] for o in orfs)

    param_map = {p['key']: p['value'] for p in view['params']}
    assert param_map['top_p'] == 'Off'
    assert param_map['num_tokens'] == '22 bp'
    assert param_map['enable_sampled_probs'] == 'On'


def test_scored_perplexity_bins_and_zero_prob_safety():
    view = build({'sequence': 'ACGTACGT', 'sampled_probs': [0.0, 0.2, 0.35, 0.49, 0.5, 0.79, 0.8, 1.0]}, '')
    assert view['has_probs'] is True
    assert view['stats']['perplexity_label'] is not None
    assert view['stats']['mean_log_prob'] < 0
    bins = {b['bin']: b['count'] for b in view['prob_bins']}
    assert bins == {0: 2, 1: 2, 2: 2, 3: 2}


def test_reverse_strand_complete_orf_coordinates():
    # ATGGCTAAATAG (12 bp) -> revcomp CTATTTAGCCAT; put 18 bp ORF (ATG + 4 aa + TAA) = 18 bp
    orf_fwd = 'ATGGCTAAAGAACGTTAA'
    rc = evo2_view.reverse_complement(orf_fwd)
    view = build({'sequence': rc}, 'GG')
    items = [o for o in view['orfs']['items'] if o['complete'] and o['strand'] == '-']
    assert len(items) == 1
    assert items[0]['start'] == 3
    assert items[0]['end'] == 20
    assert items[0]['protein'] == 'MAKER'


def test_timing_fallback_and_uniform_vs_nonuniform_tokens():
    u = build({'sequence': 'ACGT', 'elapsed_ms_per_token': [10.0, 10.0, 10.0, 10.0]}, '', execution_time=0.04)
    assert u['token_ms'] == []
    assert u['stats']['avg_token_ms'] == 10.0
    assert u['stats']['elapsed_label'] == '40 ms'

    nu = build({'sequence': 'ACGT', 'elapsed_ms_per_token': [8.0, 12.5, 9.0, 15.0]}, '')
    assert nu['token_ms'] == [8.0, 12.5, 9.0, 15.0]


def test_raw_preview_omits_large_logits():
    view = build({'sequence': 'ACGT', 'logits': [[0.1] * 4 for _ in range(100)]}, '')
    assert '100 entries omitted' in view['raw_json']


def test_templates_render_for_unscored_scored_and_legacy_payloads():
    from jinja2 import Environment, FileSystemLoader

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = Environment(loader=FileSystemLoader(os.path.join(root, 'templates')))
    overview_tpl = env.get_template('partials/_evo2_overview.html')
    seq_tpl = env.get_template('partials/_evo2_sequence.html')

    base_ctx = {
        'job': {'job_id': 'c58bd2f0-e429-4e3a-aa78-799481733c49', 'execution_time': 2.1, 'output_file': '/tmp/x.json'},
        'metadata': {'model_name': 'Arc Evo 2'},
        'model_display_name': 'Arc Evo 2',
    }

    unscored = build({'sequence': 'GTGAGGATAGTGAGGTGGGTGA', 'sampled_probs': [], 'elapsed_ms': 2084}, 'AAATGAGAGGTGAGGAGTGTGAGGTAA')
    html_u = overview_tpl.render(evo2_view=unscored, **base_ctx)
    seq_u = seq_tpl.render(evo2_view=unscored, **base_ctx)
    assert 'evo2-preview-seq' in html_u
    assert 'evo2-callout' in html_u
    assert 'evo2-gc-chart' in html_u
    assert 'id="evo2-legend-prob" aria-hidden="true" hidden' in seq_u
    assert 'id="evo2-legend-base" aria-hidden="true">' in seq_u
    assert 'data-color="base"' in seq_u

    scored = build({'sequence': 'ACGTACGTACGT', 'sampled_probs': [0.9, 0.2, 0.7, 0.85, 0.4, 0.95, 0.6, 0.1, 0.8, 0.9, 0.5, 0.75]}, 'TTAA')
    html_s = overview_tpl.render(evo2_view=scored, **base_ctx)
    seq_s = seq_tpl.render(evo2_view=scored, **base_ctx)
    assert 'evo2-prob-chart' in html_s
    assert 'Perplexity' in html_s
    assert 'evo2-callout' not in html_s
    assert 'id="evo2-legend-prob" aria-hidden="true">' in seq_s
    assert 'id="evo2-legend-base" aria-hidden="true" hidden' in seq_s

    # Legacy dict shape (in case templates reload before Python worker restarts)
    legacy = {
        'seed': 'TTAA',
        'generated': 'ACGT',
        'probs': [],
        'has_probs': False,
        'low_threshold': 0.5,
        'stats': {
            'seed_length': 4,
            'generated_length': 4,
            'total_length': 8,
            'seed': {'length': 4, 'counts': {'A': 2, 'C': 0, 'G': 0, 'T': 2}, 'other': 0, 'pcts': {'A': 50.0, 'C': 0.0, 'G': 0.0, 'T': 50.0}, 'gc_pct': 0.0},
            'generated': {'length': 4, 'counts': {'A': 1, 'C': 1, 'G': 1, 'T': 1}, 'other': 0, 'pcts': {'A': 25.0, 'C': 25.0, 'G': 25.0, 'T': 25.0}, 'gc_pct': 50.0},
            'longest_run': {'length': 1, 'base': 'A', 'position': 5},
        },
        'lowest': [],
    }
    html_l = overview_tpl.render(evo2_view=legacy, **base_ctx)
    assert 'evo2-preview-seq' in html_l
    assert 'too short' not in html_l
    assert 'Sequence properties' not in html_l

    cold = build({'sequence': 'ACGT', 'elapsed_ms': 2084}, '', execution_time=956.83)
    assert cold['stats']['timing_is_inference'] is True
    assert cold['stats']['elapsed_label'] == '2.08 s'
    assert cold['stats']['total_job_label'] == '15m 57s'


def test_evo2_js_has_no_innerhtml_and_view_output_has_data_tab():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, 'static', 'js', 'evo2_output.js'), encoding='utf-8') as f:
        js = f.read()
    assert '.innerHTML' not in js

    with open(os.path.join(root, 'templates', 'view_output.html'), encoding='utf-8') as f:
        tpl = f.read()
    assert 'data-tab="metrics"' in tpl
    assert 'btn.dataset.tab === tabId' in tpl
    assert tpl.count('Large Evo 2 response archived as ZIP') == 1
