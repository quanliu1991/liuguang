import unittest

from services.agent.state_machine import (
    ACTION_STATUSES,
    InvalidActionTransition,
    transition_action,
)


class AgentStateMachineTest(unittest.TestCase):
    def test_allowed_statuses_are_complete(self):
        self.assertEqual(
            ACTION_STATUSES,
            {
                "proposed",
                "confirmed",
                "running",
                "succeeded",
                "failed",
                "cancelled",
                "expired",
            },
        )

    def test_proposed_can_confirm_cancel_or_expire(self):
        self.assertEqual(transition_action("proposed", "confirmed"), "confirmed")
        self.assertEqual(transition_action("proposed", "cancelled"), "cancelled")
        self.assertEqual(transition_action("proposed", "expired"), "expired")

    def test_confirmed_can_run_cancel_or_expire(self):
        self.assertEqual(transition_action("confirmed", "running"), "running")
        self.assertEqual(transition_action("confirmed", "cancelled"), "cancelled")
        self.assertEqual(transition_action("confirmed", "expired"), "expired")

    def test_running_can_succeed_or_fail(self):
        self.assertEqual(transition_action("running", "succeeded"), "succeeded")
        self.assertEqual(transition_action("running", "failed"), "failed")

    def test_terminal_states_cannot_transition(self):
        for current in ("succeeded", "failed", "cancelled", "expired"):
            with self.subTest(current=current):
                with self.assertRaises(InvalidActionTransition):
                    transition_action(current, "running")

    def test_cannot_skip_from_proposed_to_running(self):
        with self.assertRaises(InvalidActionTransition):
            transition_action("proposed", "running")

    def test_unknown_status_is_rejected(self):
        with self.assertRaises(InvalidActionTransition):
            transition_action("proposed", "done")


if __name__ == "__main__":
    unittest.main()
