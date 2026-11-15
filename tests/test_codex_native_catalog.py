"""Native image-family selection is separate from wire and reported identity."""
from pathlib import Path
import sys
import unittest
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import image_contract

class NativeCatalogTests(unittest.TestCase):

    def test_default_is_native_selector_and_family_does_not_pin_variant(self):
        self.assertEqual(image_contract.routing_defaults()['models_by_provider']['codex'], 'codex-native-default')
        cap = image_contract.provider_capability('codex', 'codex-native-default')
        self.assertEqual(cap['image_family'], 'gpt-image-2.6')
        self.assertEqual(cap['model_wire'], 'gpt-image-2')
        self.assertEqual(cap['model_selection'], 'provider_default')
        self.assertEqual(cap['model_transport'], 'codex_images')
        self.assertEqual(cap['image_family_evidence'], 'official_announcement')
        self.assertIn('2.6', cap['display_name'])
        self.assertFalse(cap['can_pin_model'])
        self.assertFalse(cap['verification']['real_generation_verified'])
        self.assertEqual(cap['max_reference_images'], 5)
        self.assertEqual(cap['output_formats'], [])
        self.assertNotIn('model_reported', cap)

    def test_native_selector_cannot_be_routed_to_public_api(self):
        self.assertFalse(image_contract.provider_capability('openai', 'codex-native-default')['studio_allowed'])
        self.assertTrue(image_contract.provider_capability('openai', 'gpt-image-2.6-sunburst')['can_pin_model'])
        self.assertFalse(image_contract.provider_capability('codex', 'gpt-image-2.6-sunburst')['studio_allowed'])

    def test_old_explicit_request_and_native_aliases_stay_distinct(self):
        catalog = image_contract.model_catalog()
        self.assertEqual(catalog['gpt-image-2']['providers'], ['codex', 'openai'])
        for alias in ('codex-image', 'gpt-image', 'gpt-image-2.6'):
            self.assertIn(alias, catalog['codex-native-default']['aliases'])
            self.assertNotIn(alias, catalog['gpt-image-2']['aliases'])
        self.assertFalse(image_contract.provider_capability('codex', 'gpt-image-2')['can_pin_model'])

    def test_selection_metadata_is_copied_and_only_native_studio_row_owns_family(self):
        cap = image_contract.provider_capability('codex', 'codex-native-default')
        cap['display_name'] = 'changed'
        self.assertNotEqual(image_contract.provider_capability('codex', 'codex-native-default')['display_name'], 'changed')
        rows = image_contract.studio_model_rows()
        native = [r for r in rows if r['model'] == 'codex-native-default']
        self.assertEqual([r['provider'] for r in native], ['codex'])
        legacy = next((r for r in rows if r['provider'] == 'codex' and r['model'] == 'gpt-image-2'))
        self.assertNotIn('image_family', legacy)
if __name__ == '__main__':
    unittest.main()
