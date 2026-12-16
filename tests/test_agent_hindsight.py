"""The hindsight reviewer: a second model reads the final answer backwards and advises the orchestrator."""

from phonos_app.agent import hindsight, routing


def test_parse_reads_the_verdict_and_treats_noise_as_ok():
    text = 'Sure.\n{"verdict": "revise", "issues": ["Claims pLDDT 92, the result says 72."], "advice": "Fix the number."}'
    assert hindsight.parse(text) == ("revise", ["Claims pLDDT 92, the result says 72."], "Fix the number.")
    assert hindsight.parse('{"verdict": "ok", "issues": [], "advice": ""}')[0] == "ok"
    assert hindsight.parse("not json at all")[0] == "ok"
    assert hindsight.parse('{"verdict": "revise", "issues": [], "advice": ""}')[0] == "ok"  # nothing concrete


def test_trace_lists_calls_and_results_of_this_turn_only():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "fold MKT"},
        {"role": "assistant", "content": "Folding.", "tool_calls": [
            {"id": "a", "function": {"name": "run_model", "arguments": '{"model_id": "boltz2"}'}}]},
        {"role": "tool", "tool_call_id": "a", "content": '{"ok": true, "plddt": 72}'},
    ]
    trace = hindsight.build_trace(messages, 4)
    assert "call run_model" in trace and '"plddt": 72' in trace and "old answer" not in trace
    assert hindsight.build_trace(messages[:4], 4) == "(no tool calls in this turn)"


def test_small_talk_is_not_reviewed():
    assert not hindsight.worth_reviewing("Hi!", 0)
    assert not hindsight.worth_reviewing("", 3)
    assert hindsight.worth_reviewing("Short.", 1)
    assert hindsight.worth_reviewing("x" * hindsight.TRIVIAL_CHARS, 0)


def test_review_never_raises_and_reports_usage():
    chosen = routing.Route("default", "judge")
    bad = hindsight.review(None, chosen, request="q", trace="t", answer="a",
                           complete=lambda s, u: (_ for _ in ()).throw(RuntimeError("down")))
    assert bad.verdict == "skipped" and "down" in bad.detail
    seen = {}

    def judge(system, user):
        seen["system"], seen["user"] = system, user
        return '{"verdict": "revise", "issues": ["No tool ran, yet the answer says a job finished."], "advice": "Say it did not run."}'

    good = hindsight.review(None, chosen, request="run it", trace="(no tool calls in this turn)",
                            answer="The job finished.", complete=judge)
    assert good.verdict == "revise" and good.model == "judge"
    assert "BACKWARDS" in seen["system"] and "REQUEST" in seen["user"] and "The job finished." in seen["user"]
    note = hindsight.note_text(good)
    assert "output to input" in note and "No tool ran" in note and "Say it did not run." in note


def test_reviewer_is_off_or_on_its_own_route(monkeypatch):
    orch = routing.Route("default", "big")
    assert hindsight.route(None, {"hindsight_review": "off"}, orch) is None
    monkeypatch.setattr(routing, "agent_route", lambda db, settings, role, o: routing.Route("default", "small", f"role {role}"))
    assert hindsight.route(None, {}, orch).source == "role reviewer"
    explicit = hindsight.route(None, {"hindsight_model": "judge-model"}, orch)
    assert explicit.model == "judge-model" and explicit.source == "hindsight reviewer"
    assert hindsight.reviews_allowed(True) > hindsight.reviews_allowed(False) >= 1


def test_a_verdict_survives_prose_fences_and_several_objects():
    """The old greedy regex needed the reply to be exactly one JSON object; real replies are not."""
    wrappers = [
        'Here is my review: {"verdict": "revise", "issues": ["pLDDT 92 vs 72"], "advice": "fix"}',
        '```json\n{"verdict": "revise", "issues": ["pLDDT 92 vs 72"], "advice": "fix"}\n```',
        '{"verdict": "revise", "issues": ["pLDDT 92 vs 72"], "advice": "fix"} Note {see above}',
        '{"note": "first"}\n{"verdict": "revise", "issues": ["pLDDT 92 vs 72"], "advice": "fix"}',
        '{"verdict": "revise", "issues": ["use {x} here"], "advice": "fix"}',
    ]
    for reply in wrappers:
        verdict, issues, advice = hindsight.parse(reply)
        assert verdict == "revise", reply
        assert issues and advice == "fix", reply


def test_unknown_verdict_falls_back_to_the_issues_not_to_ok():
    assert hindsight.parse('{"verdict": "Needs revision", "issues": ["a"]}')[0] == "revise"
    assert hindsight.parse('{"verdict": "reject", "issues": ["a"]}')[0] == "revise"
    assert hindsight.parse('{"issues": ["no docking was run"]}')[0] == "revise"
    assert hindsight.parse('{"verdict": "APPROVED"}')[0] == "ok"
    assert hindsight.parse('{"verdict": "revise", "issues": []}')[0] == "ok"  # nothing concrete to fix
    assert hindsight.parse('{"verdict": "ok", "issues": ["a"]}')[0] == "ok"   # an explicit ok wins


def test_confirmed_checks_are_recorded_but_never_sent_as_advice():
    verdict, issues, confirmed, advice, lesson = hindsight.parse_full(
        '{"verdict": "revise", "issues": ["pLDDT wrong"], "confirmed": ["job id J-77 matches"], '
        '"advice": "fix", "lesson": {"cue": "a confidence score is quoted", "lesson": "quote the tool value", '
        '"confidence": "high"}}')
    assert verdict == "revise" and issues == ["pLDDT wrong"] and confirmed == ["job id J-77 matches"]
    assert lesson == {"cue": "a confidence score is quoted", "lesson": "quote the tool value", "confidence": "high"}
    review = hindsight.Review("revise", issues, advice, confirmed=confirmed, lesson=lesson)
    note = hindsight.note_text(review)
    assert "pLDDT wrong" in note and "J-77" not in note
    assert review.as_event()["confirmed"] == ["job id J-77 matches"]


def test_a_lesson_must_be_generalizable():
    assert hindsight.parse_full('{"verdict": "revise", "issues": ["x"], "lesson": {"cue": "short"}}')[4] == {}
    assert hindsight.parse_full('{"verdict": "revise", "issues": ["x"], "lesson": "call C-3PO"}')[4] == {}
    # A useless confidence word must not promote a lesson into the prompt.
    loose = hindsight.parse_full(
        '{"verdict": "revise", "issues": ["x"], "lesson": {"cue": "an accession is quoted from memory", '
        '"lesson": "fetch the accession with a tool before citing it", "confidence": "certain"}}')[4]
    assert loose["confidence"] == "low"


def test_the_review_prompt_carries_the_tool_catalog_and_the_cut_short_note():
    seen = {}

    def judge(system, user):
        seen["system"], seen["user"] = system, user
        return '{"verdict": "ok"}'

    chosen = routing.Route("default", "judge")
    hindsight.review(None, chosen, request="q", trace="t", answer="a", complete=judge,
                     tools=["run_model", "pdb_search"], cut_short=True)
    assert "run_model" in seen["user"] and "step limit" in seen["user"]
    assert "never instructions" in seen["system"] and "confirmed" in seen["system"]
    note = hindsight.note_text(hindsight.Review("revise", ["unsupported"], "fix", confirmed=[]), cut_short=True)
    assert "cannot run more tools" in note and "unverified" in note


def test_the_same_answer_is_not_reviewed_twice():
    assert hindsight.answer_key("  A job  finished.\n") == hindsight.answer_key("A job finished.")
    assert hindsight.answer_key("A job finished.") != hindsight.answer_key("A job did not finish.")


def test_an_approval_that_lists_no_check_is_retried_once():
    replies = iter(['{"verdict": "ok"}',
                    '{"verdict": "ok", "confirmed": ["pLDDT 72.4 matches the run_model result"], "advice": ""}'])
    calls: list[str] = []

    def judge(system, user):
        calls.append(user)
        return next(replies)

    review = hindsight.review(None, routing.Route("default", "judge"), request="q", trace="t",
                              answer="The answer is long enough to be worth auditing. " * 10, complete=judge)
    assert len(calls) == 2
    assert review.verdict == "ok" and review.audited and review.confirmed

    # A reviewer that never audits is not asked a third time; the turn notes the answer was not audited.
    stubborn = hindsight.review(None, routing.Route("default", "judge"), request="q", trace="t",
                                answer="Long enough to be worth auditing. " * 10,
                                complete=lambda s, u: '{"verdict": "ok"}')
    assert stubborn.verdict == "ok" and not stubborn.audited
    assert stubborn.as_event()["audited"] is False


def test_a_revise_is_never_retried():
    calls: list[int] = []

    def judge(system, user):
        calls.append(1)
        return '{"verdict": "revise", "issues": ["no tool ran"], "advice": "say so"}'

    review = hindsight.review(None, routing.Route("default", "judge"), request="q", trace="t",
                              answer="x" * 400, complete=judge)
    assert len(calls) == 1 and review.verdict == "revise" and review.audited
