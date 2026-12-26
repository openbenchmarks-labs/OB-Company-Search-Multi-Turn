from __future__ import annotations

import json
import unittest

from harness.answer_parser import normalize_domain, parse_company_set


class AnswerParserTests(unittest.TestCase):
    def test_normalize_domain_handles_query_fragment_and_protocol_relative(self) -> None:
        self.assertEqual(normalize_domain("acme.com?utm=1"), "acme.com")
        self.assertEqual(normalize_domain("www.acme.com#about"), "acme.com")
        self.assertEqual(normalize_domain("//www.acme.com/team"), "acme.com")
        self.assertEqual(normalize_domain("https://WWW.Acme.com:8443/path"), "acme.com")
        self.assertIsNone(normalize_domain("https://[invalid"))

    def test_parse_company_set_handles_non_list_cited_urls_and_evidence(self) -> None:
        raw = json.dumps(
            {
                "companies": [
                    {
                        "name": "Acme",
                        "domain": "acme.com?ref=search",
                        "cited_urls": "https://acme.com/about",
                        "evidence": {
                            "url": "https://news.example/acme",
                            "claim": "Backed by Example Ventures",
                        },
                    },
                    {
                        "name": "Beta Corp",
                        "domain": "https://[invalid",
                        "cited_urls": 12345,
                        "evidence": True,
                    },
                ]
            }
        )
        parsed = parse_company_set(raw)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].domain, "acme.com")
        self.assertEqual(
            parsed[0].cited_urls,
            ["https://acme.com/about", "https://news.example/acme"],
        )
        self.assertEqual(
            parsed[0].evidence,
            [{"url": "https://news.example/acme", "claim": "Backed by Example Ventures"}],
        )
        self.assertEqual(parsed[1].name, "Beta Corp")
        self.assertIsNone(parsed[1].domain)
        self.assertEqual(parsed[1].cited_urls, [])
        self.assertEqual(parsed[1].evidence, [])

    def test_parse_company_set_non_string_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            parse_company_set(None)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
