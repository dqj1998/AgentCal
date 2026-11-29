import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agentcal.agents.marketing import FILE_REFERENCE, MarketingAgent
from agentcal.runner.protocol import AgentError


class _GateReached(Exception):
    pass


class _FakeOutlet:
    name = 'medium'
    spec = {}

    def measure(self, text):
        return len(text)


class MarketingFileReferenceTests(unittest.TestCase):
    def test_generic_product_file_word_is_not_attachment_reference(self):
        self.assertIsNone(FILE_REFERENCE.search('一个 Orb 文件同时包含知识、索引与运行时。'))

    def test_explicit_attachment_reference_is_still_detected(self):
        self.assertIsNotNone(FILE_REFERENCE.search('请发布附件中的原文。'))
        self.assertIsNotNone(FILE_REFERENCE.search('请上传文件后发布。'))

    def test_generate_does_not_raise_no_source_text_for_generic_file_word(self):
        with TemporaryDirectory() as tmp:
            settings = {'artifacts_dir': tmp, 'outlet': {'name': 'medium'}}
            task = {
                'id': 'tsk_file_reference',
                'prompt': '产品说明：一个 Orb 文件同时包含知识、索引与运行时。',
                'intent': {
                    'event_id': 'evt_file_reference',
                    'outlet': 'medium',
                    'source_as_copy': False,
                },
            }
            agent = MarketingAgent(settings)
            with patch.object(agent, '_outlet_obj', return_value=_FakeOutlet()), patch(
                'agentcal.agents.marketing.Copywriter', side_effect=_GateReached
            ):
                try:
                    agent._generate(task, settings)
                except AgentError as exc:
                    detail = str(exc) + ' ' + ' '.join(str(part) for part in getattr(exc, 'args', ()))
                    self.assertNotIn('no_source_text', detail)
                except _GateReached:
                    pass


if __name__ == '__main__':
    unittest.main()
