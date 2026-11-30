import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from agentcal.agents.outlets.substack import SubstackOutlet, TITLE
from agentcal.runner.protocol import Step


class FakeSession:
    def __init__(self):
        self.value = ''
        self.fill_calls = 0
        self.sleeps = []

    def fill(self, selector, text):
        self.fill_calls += 1
        if self.fill_calls == 1:
            raise TimeoutError(
                'Locator.click: Timeout 30000ms exceeded. '
                'waiting for locator(textarea[placeholder=Title]).first'
            )
        self.value = text

    def evaluate(self, script):
        return self.value

    def sleep(self, seconds):
        self.sleeps.append(seconds)


class TestSubstackTitleRetry(unittest.TestCase):
    def test_title_step_recovers_from_transient_fill_timeout(self):
        outlet = SubstackOutlet()
        session = FakeSession()
        outlet._session = session
        ctx = {'content': 'A title' + chr(10) + chr(10) + 'Body', 'task': {}}

        outlet.perform(Step('title', TITLE), ctx)

        self.assertEqual(session.value, 'A title')
        self.assertEqual(session.fill_calls, 2)
        self.assertTrue(session.sleeps)


if __name__ == '__main__':
    unittest.main()
