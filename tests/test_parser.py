import unittest

import scraper


INFERRED_CHIP = """
<span class="mas-chip "
      data-maturity-attr="offers_bounty" data-maturity-state="guessed"
      title="inferred">
  <i class="mas-dot mas-dot-guessed"></i>Offers a bounty
</span>
"""

NOT_SET_CHIP = """
<span class="mas-chip off"
      data-maturity-attr="offers_bounty" data-maturity-state="not_set"
      title="not set">
  <i class="mas-dot mas-dot-not_set"></i>Offers a bounty
</span>
"""

MAT_MET = """
<div class="mat-item" data-maturity-attr="offers_bounty"
     data-maturity-label="Offers bounty" data-maturity-verifiable="false">
  <svg class="mat-icon icon-check"></svg>
  <span class="met">Offers bounty</span>
  <span class="sr-only"> — met</span>
</div>
"""

MAT_UNMET = """
<div class="mat-item" data-maturity-attr="offers_bounty"
     data-maturity-label="Offers bounty" data-maturity-verifiable="false">
  <svg class="mat-icon icon-x"></svg>
  <span class="unmet">Offers bounty</span>
  <span class="sr-only"> — not met</span>
</div>
"""


class DetectBountyTests(unittest.TestCase):
    def test_inferred_chip_is_a_bounty(self):
        self.assertEqual(
            scraper.detect_bounty(INFERRED_CHIP),
            (True, "inferred", "guessed"),
        )

    def test_not_set_chip_is_not_a_bounty(self):
        self.assertEqual(
            scraper.detect_bounty(NOT_SET_CHIP),
            (False, "", "not_set"),
        )

    def test_met_checklist_item_is_a_bounty(self):
        self.assertEqual(
            scraper.detect_bounty(MAT_MET),
            (True, "met", "met"),
        )

    def test_unmet_checklist_item_is_not_a_bounty(self):
        self.assertEqual(
            scraper.detect_bounty(MAT_UNMET),
            (False, "", "unmet"),
        )

    def test_positive_signal_wins_when_both_widgets_exist(self):
        page = NOT_SET_CHIP + MAT_MET
        self.assertEqual(
            scraper.detect_bounty(page),
            (True, "met", "met"),
        )


class NameAndUrlTests(unittest.TestCase):
    def test_extract_name_from_org_header(self):
        page = (
            '<div class="org-header-name">\n'
            "  <h2>ACME &amp; Co</h2>\n"
            "</div>"
        )
        self.assertEqual(scraper.extract_name(page, "acme-123456"), "ACME & Co")

    def test_extract_name_falls_back_to_title(self):
        page = "<title>Example Corp - VDP Programs - disclose.io</title>"
        self.assertEqual(scraper.extract_name(page, "example-123456"), "Example Corp")

    def test_extract_canonical_accepts_https(self):
        page = '<link rel="canonical" href="https://directory.disclose.io/o/acme-123456">'
        self.assertEqual(
            scraper.extract_canonical(page, "acme-123456"),
            "https://directory.disclose.io/o/acme-123456",
        )

    def test_extract_canonical_rejects_non_http_url(self):
        page = '<link rel="canonical" href="javascript:alert(1)">'
        self.assertEqual(
            scraper.extract_canonical(page, "acme-123456"),
            "https://directory.disclose.io/o/acme-123456",
        )


if __name__ == "__main__":
    unittest.main()
