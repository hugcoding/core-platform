import json
import unittest
from unittest.mock import patch
from urllib.error import URLError

from core.semantic import workset_ollama as ai
from core.semantic.rag import GenerationRequest, _is_local_endpoint
from core.semantic.workset_llm import validate_proposal

IP = "192.168.68.102"
REQUEST = GenerationRequest(ai.MODEL, "Test", "Brief")
VALID = dict(file_id=42, abstained=False, category_code="work_career",
             family_code="motivation_letters", lifecycle="active",
             privacy_advice="low", confidence="high", relation_kind="none",
             related_file_ids=[], reason="Dit is een motivatiebrief.")


class TestWorksetOllama(unittest.TestCase):
    def test_strict_proposal(self):
        for change in ({"date": "2023"}, {"file_id": 41}, {"abstained": 1},
                       {"confidence": "sure"}, {"related_file_ids": [99]}):
            content = ai.checked_content(json.dumps(VALID | change), ai.schema(42))
            self.assertTrue(validate_proposal(content, 42)["abstained"])

    def test_no_general_dns_exception(self):
        self.assertFalse(_is_local_endpoint(ai.ENDPOINT))
        with self.assertRaises(ValueError):
            ai.WorksetOllama(42, 30, "8.8.8.8")

    @patch("http.client.HTTPConnection")
    @patch("socket.gethostbyname_ex")
    def test_dns_pin(self, resolve, http):
        for addresses in ([], ["192.168.68.107"], [IP, "8.8.8.8"]):
            resolve.return_value = (ai.HOST, [], addresses)
            with self.assertRaises(URLError):
                ai.WorksetOllama(42, 30, IP).generate(REQUEST)
        http.return_value.request.assert_not_called()

    @patch("http.client.HTTPConnection")
    @patch("socket.gethostbyname_ex", return_value=(ai.HOST, [], [IP]))
    def test_single_request(self, resolve, http):
        response = http.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({"choices": [{"finish_reason": "stop",
            "message": {"content": json.dumps(VALID)}}]})
        result = ai.WorksetOllama(42, 30, IP).generate(REQUEST)
        self.assertFalse(validate_proposal(result["content"], 42)["abstained"])
        http.assert_called_once_with(IP, 11434, timeout=30)
        body = json.loads(http.return_value.request.call_args.args[2])
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertTrue(body["response_format"]["json_schema"]["strict"])
        response.status = 302
        with self.assertRaises(URLError):
            ai.WorksetOllama(42, 30, IP).generate(REQUEST)
        self.assertEqual(http.return_value.request.call_count, 2)
