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


class RealFileTest(unittest.TestCase):
    def setUp(self):
        self.kinds = kindslib.Kinds.from_file(REAL)

    def test_the_heim_file_validates(self):
        self.assertEqual(self.kinds.version, 1)
        self.assertEqual(self.kinds.queue_order[0], "agent:dev")
        self.assertIn("agent:summarize", self.kinds.kinds)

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
        self.assertIn("missing_inputs", plan.stop_and_ask)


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


if __name__ == "__main__":
    unittest.main()
