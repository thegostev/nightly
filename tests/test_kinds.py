"""The shared kinds resolver: table tests from (labels, state, description) to a
Work plan or a skip reason. The resolver lives in Heim/agents/kindslib.py and is
loaded exactly as Nightly loads it.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEIM = ROOT.parents[1]
sys.path.insert(0, str(HEIM))

import kindslib  # noqa: E402

REAL = HEIM / "kinds.yaml"


def issue(*labels, state="backlog", description="", delegate=None):
    return {
        "id": "LAG-1", "identifier": "LAG-1", "title": "An issue",
        "description": description, "url": "https://linear.app/lage/issue/LAG-1",
        "state": {"type": state, "name": state},
        "labels": {"nodes": [{"id": name, "name": name} for name in labels]},
        "delegate": delegate,
    }


MINIMAL = """
version: 1
queue_order: [agent:dev, agent:summarize]
defaults:
  guardrails: [core]
  budget: {max_turns: 4, timeout_min: 2}
kinds:
  agent:dev:
    description: Code.
    handler: dev
  agent:summarize:
    description: Notes.
    default_blocks: [notes]
    blocks:
      notes:
        mode: recipe
        steps:
          - Read it.
          - Write the notes.
"""

# The example Kinds exactly as the how-to writes them (kinds-yaml-guide.md).
EXAMPLES = """
version: 1

queue_order: [agent:dev, agent:job-opening, agent:summarize, agent:research, agent:freestyle]

defaults:
  agents: [familiar, nightly]
  budget: {max_turns: 40, timeout_min: 20}
  output:
    comment: [verdict, bullets_3_5, sources_dated, gaps_assumptions_2]
    long: linear_document
  guardrails: [core, errand-output]
  gates:
    web: read
    linear_write: [comment, document, label]

kinds:
  agent:job-opening:
    description: A job opening Alex might apply to.
    default_blocks: [decode, reputation, fit, extras]
    blocks:
      decode:
        mode: recipe
        steps:
          - Archetype - what kind of person they want, in one line.
          - Must-haves vs nice-to-haves.
          - Hidden signals (team stage, on-call, pace, "fast-paced" = red flag).
          - Pay, contract type (B2B?), location and remote rules.
      reputation:
        mode: outcome
        goal: Verdict on the company - proceed, caution, avoid, or not enough evidence.
        done_when:
          - At least 3 dated sources (reviews, news, forums).
          - Recurring complaints named, or "none found".
      fit:
        mode: outcome
        goal: Fit vs Alex's targets - pay floor, remote EU, infra/platform work.
        done_when:
          - Each target marked meet, miss or unknown, with its evidence.
          - One line on whether to apply, given the gaps.
      interview:
        mode: outcome
        goal: Top 10 likely questions, each linked to one of Alex's stories.
        done_when:
          - Every question maps to a story or is marked "no story yet".
      extras:
        mode: explore
        question: What else would change the apply / don't-apply call?

  agent:summarize:
    description: A course, video, PDF or thread to turn into notes.
    default_blocks: [notes]
    blocks:
      notes:
        mode: recipe
        steps:
          - 5-7 key ideas in plain words.
          - What Alex can do with it (max 3 actions).
          - What is still unverified.

  agent:research:
    description: A defined question to answer with a sourced brief and a recommendation.
    default_blocks: [brief]
    blocks:
      brief:
        mode: recipe
        steps:
          - Choose the most useful research question from the title and context.
          - Find at least 3 dated sources; prefer primary ones.
          - The Verdict line is the recommendation, with its main reason.
          - 3-5 bullets carry the sourced brief - the answer, not the search log.
          - The second Gaps / assumptions item is what is still unverified.

  agent:freestyle:
    description: Anything. Do what adds the most value for Alex.
    default_blocks: [choose]
    blocks:
      choose:
        mode: explore
        question: What would help Alex most with this issue?
        ideas: [risks, next_3_actions, missing_info, options, reputation_check, cost_estimate]
        start_with: "What I chose and why"

  agent:dev:
    description: Code work. Uses each agent's own dev flow.
    handler: dev
"""


class RealFileTest(unittest.TestCase):
    def setUp(self):
        self.kinds = kindslib.Kinds.from_file(REAL)

    def test_the_heim_file_validates(self):
        self.assertEqual(self.kinds.version, 1)
        self.assertEqual(self.kinds.queue_order, [
            "agent:dev", "agent:job-opening", "agent:summarize",
            "agent:research", "agent:freestyle"])
        self.assertIn("agent:summarize", self.kinds.kinds)

    def test_the_three_new_starting_kinds_are_defined(self):
        self.assertEqual(set(self.kinds.kinds), {
            "agent:dev", "agent:job-opening", "agent:summarize",
            "agent:research", "agent:freestyle"})

    def test_each_starting_kind_resolves(self):
        for label in self.kinds.queue_order:
            with self.subTest(label):
                result = self.kinds.resolve(issue(label))
                self.assertTrue(result.ok, result.skip)
                self.assertEqual(result.plan.kind_label, label)

    def test_job_opening_has_its_five_blocks(self):
        kind = self.kinds.kinds["agent:job-opening"]
        self.assertEqual([block.name for block in kind.blocks],
                         ["decode", "reputation", "fit", "extras"])
        self.assertEqual([block.mode for block in kind.blocks],
                         ["recipe", "outcome", "outcome", "explore"])
        self.assertNotIn("interview", kind.default_blocks)
        self.assertIn("interview", kind.all_blocks)
        self.assertEqual(kind.all_blocks["interview"].mode, "outcome")

    def test_job_opening_reputation_names_the_four_verdicts(self):
        reputation = self.kinds.kinds["agent:job-opening"].all_blocks["reputation"]
        for word in ("proceed", "caution", "avoid", "not enough evidence"):
            self.assertIn(word, reputation.goal)
        self.assertEqual(len(reputation.done_when), 2)
        self.assertIn("3 dated sources", reputation.done_when[0])

    def test_job_opening_fit_measures_alexs_targets(self):
        fit = self.kinds.kinds["agent:job-opening"].all_blocks["fit"]
        self.assertIn("Alex's targets", fit.goal)
        self.assertTrue(fit.done_when)

    def test_research_is_a_sourced_brief_with_a_recommendation(self):
        blocks = self.kinds.kinds["agent:research"].blocks
        self.assertEqual([block.name for block in blocks], ["brief"])
        self.assertEqual(blocks[0].mode, "recipe")
        text = " ".join(blocks[0].steps).lower()
        self.assertIn("question", text)
        self.assertIn("source", text)
        self.assertIn("recommendation", text)
        self.assertIn("what is still unverified", text)

    def test_freestyle_has_the_menu_and_the_opening_line(self):
        blocks = self.kinds.kinds["agent:freestyle"].blocks
        self.assertEqual([block.name for block in blocks], ["choose"])
        self.assertEqual(blocks[0].mode, "explore")
        self.assertEqual(blocks[0].ideas, [
            "risks", "next_3_actions", "missing_info", "options",
            "reputation_check", "cost_estimate"])
        self.assertEqual(blocks[0].start_with, "What I chose and why")
        self.assertIn("Start with: What I chose and why", blocks[0].render())

    def test_agent_dev_is_a_handler_with_no_blocks(self):
        dev = self.kinds.kinds["agent:dev"]
        self.assertTrue(dev.is_dev)
        self.assertEqual(dev.blocks, [])

    def test_summarize_has_one_recipe_block(self):
        blocks = self.kinds.kinds["agent:summarize"].blocks
        self.assertEqual([block.name for block in blocks], ["notes"])
        self.assertEqual(blocks[0].mode, "recipe")
        self.assertEqual(len(blocks[0].steps), 3)

    def test_a_summarize_issue_resolves_to_the_plan(self):
        result = self.kinds.resolve(issue("agent:summarize"))
        self.assertTrue(result.ok, result.skip)
        self.assertEqual(result.plan.kind_labels, ["agent:summarize"])
        self.assertFalse(result.plan.is_dev)
        self.assertEqual([block.name for block in result.plan.kinds[0].blocks],
                         ["notes"])

    def test_the_defaults_travel_with_the_plan(self):
        plan = self.kinds.resolve(issue("agent:summarize")).plan
        self.assertIn("core", plan.guardrails)
        self.assertEqual(plan.budget["max_turns"], 40)
        self.assertEqual(plan.output["comment"][0], "verdict")
        self.assertFalse(hasattr(plan, "stop_and_ask"))
        with self.assertRaises(kindslib.KindsError):
            kindslib.Kinds(kindslib.parse_yaml(MINIMAL.replace(
                "defaults:", "defaults:\n  stop_and_ask: [missing_inputs]")))


class SelectionTableTest(unittest.TestCase):
    """One table for the selection rules the ticket names."""

    def setUp(self):
        self.kinds = kindslib.Kinds(kindslib.parse_yaml(MINIMAL))

    def test_table(self):
        cases = [
            # name, labels, state, delegate, expected skip ("" = worked)
            ("exact kind label", ("agent:summarize",), "backlog", None, ""),
            ("exact prefix only", ("agent-infra",), "backlog", None,
             "no agent:<kind> label"),
            ("a label merely containing agent", ("my-agent:dev",), "backlog", None,
             "no agent:<kind> label"),
            ("done marker", ("agent:summarize", "agent:done"), "backlog", None,
             "has agent:done"),
            ("ready for human", ("agent:summarize", "ready-for-human"), "backlog", None,
             "has ready-for-human"),
            ("needs info", ("agent:summarize", "needs-info"), "backlog", None,
             "has needs-info"),
            ("wontfix", ("agent:summarize", "wontfix"), "backlog", None,
             "has wontfix"),
            ("claim lock", ("agent:summarize",), "started", None,
             "already In Progress (claim lock)"),
            ("Todo is open", ("agent:summarize",), "unstarted", None, ""),
            ("closed", ("agent:summarize",), "completed", None, "state completed is closed"),
            ("delegated to Familiar", ("agent:summarize",), "backlog",
             {"id": "u1", "name": "Familiar"}, "delegated to another agent"),
        ]
        for name, labels, state, delegate, expected in cases:
            with self.subTest(name):
                result = self.kinds.resolve(issue(*labels, state=state,
                                                  delegate=delegate))
                self.assertEqual(result.skip, expected)
                self.assertEqual(result.ok, not expected)

    def test_dev_and_summarize_run_in_queue_order(self):
        result = self.kinds.resolve(issue("agent:summarize", "agent:dev"))
        self.assertTrue(result.ok, result.skip)
        self.assertEqual(result.plan.kind_labels, ["agent:dev", "agent:summarize"])
        self.assertTrue(result.plan.is_dev)

    def test_a_kind_missing_from_queue_order_never_runs(self):
        data = kindslib.parse_yaml(MINIMAL)
        data["kinds"]["agent:research"] = {
            "description": "Research.", "default_blocks": ["brief"],
            "blocks": {"brief": {"mode": "recipe", "steps": ["Read."]}}}
        kinds = kindslib.Kinds(data)
        result = kinds.resolve(issue("agent:research"))
        self.assertTrue(result.skip.startswith("not in Queue order"), result.skip)
        self.assertIsNone(result.plan)

    def test_an_unknown_kind_label_is_not_guessed(self):
        result = self.kinds.resolve(issue("agent:research"))
        self.assertEqual(result.skip, "no Kind defined for agent:research")

    def test_familiar_only_gets_delegated_issues(self):
        self.assertEqual(self.kinds.resolve(issue("agent:summarize"),
                                            agent="familiar").skip,
                         "not delegated to Familiar")
        delegated = issue("agent:summarize", delegate={"id": "u1"})
        self.assertTrue(self.kinds.resolve(delegated, agent="familiar").ok)

    def test_several_kinds_resolve_in_queue_order(self):
        kinds = kindslib.Kinds(kindslib.parse_yaml(EXAMPLES))
        result = kinds.resolve(issue("agent:freestyle", "agent:summarize",
                                     "agent:job-opening"))
        self.assertTrue(result.ok, result.skip)
        self.assertEqual(result.plan.kind_labels,
                         ["agent:job-opening", "agent:summarize",
                          "agent:freestyle"])
        self.assertEqual(
            [[block.name for block in kind.blocks] for kind in result.plan.kinds],
            [["decode", "reputation", "fit", "extras"], ["notes"], ["choose"]])

    def test_a_kind_agents_list_overrides_the_default(self):
        data = kindslib.parse_yaml(MINIMAL)
        data["defaults"]["agents"] = ["nightly"]
        data["kinds"]["agent:summarize"]["agents"] = ["familiar"]
        kinds = kindslib.Kinds(data)
        self.assertTrue(kinds.resolve(issue("agent:summarize"),
                                      agent="nightly").skip)
        delegated = issue("agent:summarize", delegate={"id": "u1"})
        self.assertTrue(kinds.resolve(delegated, agent="familiar").ok)


class ExampleKindsTest(unittest.TestCase):
    """Every Kind in the how-to loads, and its Blocks keep their mode fields."""

    def setUp(self):
        self.kinds = kindslib.Kinds(kindslib.parse_yaml(EXAMPLES))

    def blocks(self, label, description=""):
        result = self.kinds.resolve(issue(label, description=description))
        self.assertTrue(result.ok, result.skip)
        return result.plan.kinds[0].blocks

    def test_the_five_example_kinds_load(self):
        self.assertEqual(set(self.kinds.kinds),
                         {"agent:dev", "agent:job-opening",
                          "agent:summarize", "agent:research",
                          "agent:freestyle"})

    def test_job_opening_runs_its_default_blocks_in_order(self):
        blocks = self.blocks("agent:job-opening")
        self.assertEqual([block.name for block in blocks],
                         ["decode", "reputation", "fit", "extras"])
        self.assertEqual([block.mode for block in blocks],
                         ["recipe", "outcome", "outcome", "explore"])
        self.assertEqual(len(blocks[0].steps), 4)
        self.assertIn("Verdict on the company", blocks[1].goal)
        self.assertEqual(len(blocks[1].done_when), 2)
        self.assertIn("Alex's targets", blocks[2].goal)
        self.assertEqual(blocks[3].question,
                         "What else would change the apply / don't-apply call?")

    def test_the_recipe_block_renders_its_steps(self):
        text = self.blocks("agent:job-opening")[0].render()
        self.assertIn("### Block decode (recipe)", text)
        self.assertIn("1. Archetype", text)
        self.assertIn("4. Pay", text)

    def test_the_outcome_block_renders_goal_and_done_when(self):
        text = self.blocks("agent:job-opening")[1].render()
        self.assertIn("Goal: Verdict on the company", text)
        self.assertIn("- Recurring complaints named", text)

    def test_the_explore_block_renders_question_ideas_and_start_with(self):
        blocks = self.blocks("agent:freestyle")
        self.assertEqual([block.name for block in blocks], ["choose"])
        text = blocks[0].render()
        self.assertIn("Question: What would help Alex most", text)
        self.assertIn("risks", text)
        self.assertIn("Start with: What I chose and why", text)

    def test_the_summarize_example_still_loads(self):
        blocks = self.blocks("agent:summarize")
        self.assertEqual([block.name for block in blocks], ["notes"])
        self.assertEqual(len(blocks[0].steps), 3)

    def test_the_dev_example_is_a_handler_with_no_blocks(self):
        dev = self.kinds.kinds["agent:dev"]
        self.assertTrue(dev.is_dev)
        self.assertEqual(dev.all_blocks, {})

    def test_every_example_kind_resolves_to_a_plan(self):
        for label in ("agent:dev", "agent:job-opening", "agent:summarize",
                      "agent:research", "agent:freestyle"):
            with self.subTest(label):
                result = self.kinds.resolve(issue(label))
                self.assertTrue(result.ok, result.skip)
                self.assertEqual(result.plan.kind_label, label)


class BriefTest(unittest.TestCase):
    def setUp(self):
        self.kinds = kindslib.Kinds(kindslib.parse_yaml(MINIMAL))

    def test_a_brief_picks_the_blocks_and_adds_a_note(self):
        text = ("Some context.\n\n## Agent brief\nblocks: [notes]\n"
                "note: Poland/EU remote only.\n\n## Other\nignored")
        result = self.kinds.resolve(issue("agent:summarize", description=text))
        self.assertEqual([block.name for block in result.plan.kinds[0].blocks],
                         ["notes"])
        self.assertEqual(result.plan.note, "Poland/EU remote only.")

    def test_no_brief_keeps_the_default_blocks(self):
        result = self.kinds.resolve(issue("agent:summarize",
                                          description="No brief here."))
        self.assertEqual([block.name for block in result.plan.kinds[0].blocks],
                         ["notes"])
        self.assertEqual(result.plan.note, "")

    def test_a_brief_picks_a_block_that_is_not_in_default_blocks(self):
        kinds = kindslib.Kinds(kindslib.parse_yaml(EXAMPLES))
        text = ("## Agent brief\nblocks: [decode, interview]\n"
                "note: Poland/EU remote only. Do not contact the company.")
        result = kinds.resolve(issue("agent:job-opening", description=text))
        self.assertTrue(result.ok, result.skip)
        self.assertEqual([block.name for block in result.plan.kinds[0].blocks],
                         ["decode", "interview"])
        self.assertNotIn("interview",
                         kinds.kinds["agent:job-opening"].default_blocks)
        self.assertEqual(result.plan.note,
                         "Poland/EU remote only. Do not contact the company.")

    def test_the_brief_order_wins(self):
        kinds = kindslib.Kinds(kindslib.parse_yaml(EXAMPLES))
        text = "## Agent brief\nblocks: [extras, decode]"
        result = kinds.resolve(issue("agent:job-opening", description=text))
        self.assertEqual([block.name for block in result.plan.kinds[0].blocks],
                         ["extras", "decode"])

    def test_linear_escapes_the_brackets_and_the_brief_still_parses(self):
        # Linear stores `[a, b]` as `\[a, b\]` and adds a blank line after the
        # heading; the brief must survive that round trip.
        kinds = kindslib.Kinds(kindslib.parse_yaml(EXAMPLES))
        text = ("Some context.\n\n## Agent brief\n\nblocks: \\[decode, interview\\]\n"
                "note: Poland/EU remote only.")
        result = kinds.resolve(issue("agent:job-opening", description=text))
        self.assertTrue(result.ok, result.skip)
        self.assertEqual([block.name for block in result.plan.kinds[0].blocks],
                         ["decode", "interview"])

    def test_a_brief_block_unknown_to_every_kind_is_never_guessed(self):
        kinds = kindslib.Kinds(kindslib.parse_yaml(EXAMPLES))
        text = "## Agent brief\nblocks: [decode, missing]"
        result = kinds.resolve(issue("agent:job-opening", description=text))
        self.assertFalse(result.ok)
        self.assertIn("unknown Block", result.skip)
        self.assertIn("missing", result.skip)


class InvalidFileTest(unittest.TestCase):
    """Invalid files are rejected, not guessed (ADR 0002)."""

    def assert_rejected(self, data, fragment):
        with self.assertRaises(kindslib.KindsError) as caught:
            kindslib.Kinds(data)
        self.assertIn(fragment, str(caught.exception))

    def base(self):
        return kindslib.parse_yaml(MINIMAL)

    def test_unknown_top_level_key(self):
        data = self.base()
        data["kindsx"] = {}
        self.assert_rejected(data, "unknown top-level keys")

    def test_queue_order_must_name_a_defined_kind(self):
        data = self.base()
        data["queue_order"].append("agent:research")
        self.assert_rejected(data, "undefined Kinds")

    def test_a_block_without_a_mode(self):
        data = self.base()
        del data["kinds"]["agent:summarize"]["blocks"]["notes"]["mode"]
        self.assert_rejected(data, "no valid mode")

    def test_a_recipe_without_steps(self):
        data = self.base()
        data["kinds"]["agent:summarize"]["blocks"]["notes"]["steps"] = []
        self.assert_rejected(data, "has no steps")

    def test_a_default_block_that_does_not_exist(self):
        data = self.base()
        data["kinds"]["agent:summarize"]["default_blocks"] = ["missing"]
        self.assert_rejected(data, "default_blocks not defined")

    def test_a_kind_label_must_start_with_agent_colon(self):
        data = self.base()
        data["kinds"]["agent-job"] = data["kinds"]["agent:summarize"]
        self.assert_rejected(data, "must start with agent:")

    def test_done_is_not_a_kind(self):
        data = self.base()
        data["kinds"]["agent:done"] = {"description": "x", "handler": "dev"}
        self.assert_rejected(data, "status marker")

    def test_unknown_kind_key(self):
        data = self.base()
        data["kinds"]["agent:summarize"]["colour"] = "blue"
        self.assert_rejected(data, "unknown keys")

    def test_tabs_are_rejected(self):
        with self.assertRaises(kindslib.KindsError) as caught:
            kindslib.parse_yaml("version: 1\n\tqueue_order: []\n")
        self.assertIn("tabs", str(caught.exception))

    def test_an_unknown_mode_field_is_rejected(self):
        data = self.base()
        data["kinds"]["agent:summarize"]["blocks"]["notes"]["goal"] = "x"
        self.assert_rejected(data, "unknown keys")

    def test_an_outcome_block_without_done_when(self):
        data = self.base()
        data["kinds"]["agent:summarize"]["blocks"]["notes"] = {
            "mode": "outcome", "goal": "A verdict."}
        self.assert_rejected(data, "has no done_when")

    def test_an_explore_block_without_a_question(self):
        data = self.base()
        data["kinds"]["agent:summarize"]["blocks"]["notes"] = {
            "mode": "explore", "ideas": ["risks"]}
        self.assert_rejected(data, "has no question")

    def test_an_unknown_defaults_key(self):
        data = self.base()
        data["defaults"]["colours"] = ["blue"]
        self.assert_rejected(data, "defaults has unknown keys")

    def test_an_empty_default_blocks_list(self):
        data = self.base()
        data["kinds"]["agent:summarize"]["default_blocks"] = []
        self.assert_rejected(data, "has no default_blocks")


class YamlSubsetTest(unittest.TestCase):
    def test_flow_lists_flow_maps_and_block_text(self):
        data = kindslib.parse_yaml(
            'a: [one, "two", 3]\nb: {x: 1, y: true}\nc: |\n  first\n  second\nd: null\n')
        self.assertEqual(data["a"], ["one", "two", 3])
        self.assertEqual(data["b"], {"x": 1, "y": True})
        self.assertEqual(data["c"], "first\nsecond\n")
        self.assertIsNone(data["d"])

    def test_a_quoted_colon_is_not_a_key(self):
        data = kindslib.parse_yaml('title: "Plan: next 3 actions"\n')
        self.assertEqual(data["title"], "Plan: next 3 actions")


def test_invalid_nested_settings_and_duplicate_keys():
    import pytest
    for extra in ("  budget: {unknown: 1}", "  guardrails: [../secret]",
                  "  gates: {web: write}", "  agents: [nightly, nightly]"):
        with pytest.raises(kindslib.KindsError):
            kindslib.Kinds(kindslib.parse_yaml(MINIMAL.replace("defaults:", "defaults:\n" + extra)))


def test_one_brief_can_select_across_kinds_without_mutating_the_next_run():
    kinds = kindslib.Kinds(kindslib.parse_yaml(EXAMPLES))
    labels = ("agent:summarize", "agent:job-opening")
    first = kinds.resolve(issue(*labels, description="## Agent brief\nblocks: [interview]"))
    assert [[b.name for b in k.blocks] for k in first.plan.kinds] == [["interview"], ["notes"]]
    assert kinds.resolve(issue(*labels)).plan.kinds[0].blocks[0].name == "decode"


if __name__ == "__main__":
    unittest.main()


def test_clarification_is_not_a_deliverable():
    plan = kindslib.Kinds.from_file(REAL).resolve(issue("agent:research")).plan
    for request in ("Which OS?", "**Verdict:** Please clarify the topic.",
                    "I need more context before proceeding.\n- Which OS?",
                    "Before I begin:\n1. Which OS?\n2. What version?",
                    "NIGHTLY_NEEDS_INFO:\nWhich OS?", "<!-- agent:needs-info -->\nWhich OS?"):
        assert plan.questions_only(request)
    assert not plan.questions_only("**Verdict:** Five answered questions.\n1. Why? Because.")
