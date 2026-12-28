import json
import unittest

from tools.json_comments import loads_json_with_comments


class JsonCommentsTests(unittest.TestCase):
    def test_unterminated_trailing_comment(self) -> None:
        with self.assertRaises(json.JSONDecodeError):
            loads_json_with_comments("{} /* unfinished")

    def test_closed_comment(self) -> None:
        self.assertEqual(loads_json_with_comments("{} /* complete */"), {})
