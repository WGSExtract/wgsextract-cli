import unittest

from tools.localization.lint_next_locales import REFERENCE, missing_message_values


class NextLocaleLintTests(unittest.TestCase):
    def test_2009_reference_templates_cannot_render_without_values(self) -> None:
        english = {
            "next.references.impact": "Remove from %{folder}",
            "next.references.genomeRemovalImpact": "Remove the FASTA and indexes",
            "next.storage.used": "%{size} used",
        }
        source = """
        message("next.references.impact", { folder });
        message("next.references.genomeRemovalImpact");
        message(
            "next.references.impact",
        );
        """
        errors = missing_message_values("references/strings.ts", source, english)
        self.assertEqual(len(errors), 1)
        self.assertIn("references/strings.ts:4", errors[0])
        self.assertIn("next.references.impact", errors[0])
        deferred = 'message("next.storage.used")'
        self.assertFalse(
            missing_message_values("settings/parity-text.ts", deferred, english)
        )
        self.assertTrue(
            missing_message_values("settings/Desktop.svelte", deferred, english)
        )

    def test_2871_key_prefixes_are_not_key_references(self) -> None:
        source = 'keyPrefixes: ["next.learn.", "next.ui.learn.coverage."], key: "next.learn.title"'
        self.assertEqual(REFERENCE.findall(source), ["next.learn.title"])

    def test_static_template_literal_keys(self) -> None:
        source = (
            "message(`next.test`); message(`next.${dynamic}`); prefix=`next.prefix.`"
        )
        self.assertEqual(REFERENCE.findall(source), ["next.test"])
