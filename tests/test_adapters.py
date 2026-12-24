import unittest
from unittest.mock import patch

from perfglass import adapters


_A = 'luid_0x80000001_0x00000abc'
_B = 'luid_0x00000000_0x00000abc'


class AdapterTests(unittest.TestCase):
    def test_match_both_halves_without_collapsing_physical_nodes(self):
        catalog = {'adapters': {_B: {'name': 'Integrated'}, _A: {'name': 'Discrete'}}}
        ids = [f'{_A}_phys_0', f'{_B}_phys_1', f'{_A}_phys_12'.upper(),
               'luid_0x80000001_0x00000abd_phys_0', f'{_B}_phys_1_eng_2']
        rows = [{'adapter': key, 'gpu_shared_mib': index} for index, key in enumerate(ids)]
        info = {'adapters': rows}
        adapters.annotate_adapters(info, catalog)
        self.assertEqual([r.get('name') for r in info['adapters']],
                         ['Discrete', 'Integrated', 'Discrete', None, None])
        self.assertEqual([(r['adapter'], r['gpu_shared_mib']) for r in info['adapters']],
                         [(key, i) for i, key in enumerate(ids)])

    def test_identical_names_keep_distinct_ids_flags_and_nominal_capacities(self):
        a = adapters._Desc1(description='Same model', high=0x80000001, low=0xabc,
                            vendor=0x10de, device=0x123, video=8 << 30, system=0, shared=16 << 30)
        b = adapters._Desc1(description='Same model', high=0, low=0xabc, flags=2, video=0)
        with patch.object(adapters, '_descriptions', return_value=[b, a]):
            catalog = adapters.adapter_catalog()
        self.assertEqual(catalog['status'], 'ok')
        devices = catalog['adapters']
        self.assertEqual(devices[_A]['name'], devices[_B]['name'])
        self.assertEqual(devices[_A]['vendor_id'], '0x10de')
        self.assertEqual(devices[_A]['device_id'], '0x0123')
        self.assertFalse(devices[_A]['software'])
        self.assertTrue(devices[_B]['software'])
        self.assertEqual(devices[_A]['dedicated_video_mib'], 8192)
        self.assertEqual(devices[_A]['dedicated_system_mib'], 0)
        self.assertEqual(devices[_A]['shared_system_mib'], 16384)
        self.assertEqual(devices[_B]['dedicated_video_mib'], 0)

    def test_dxgi_outage_does_not_erase_counters_or_invent_a_match(self):
        with patch.object(adapters, '_descriptions', side_effect=OSError('DXGI unavailable')):
            catalog = adapters.adapter_catalog()
        self.assertEqual(catalog['status'], 'unavailable')
        self.assertIn('DXGI unavailable', catalog['reason'])
        info = {'adapters': [{'adapter': f'{_A}_phys_0', 'gpu_engine_pct': 31.0}]}
        adapters.annotate_adapters(info, catalog)
        self.assertEqual(info['adapters'], [{'adapter': f'{_A}_phys_0', 'gpu_engine_pct': 31.0}])

    def test_interrupted_enumeration_retains_known_matches(self):
        def interrupted(*args):
            yield adapters._Desc1(description='Integrated', low=0xabc)
            raise OSError('adapter removed')

        with patch.object(adapters, '_descriptions', interrupted):
            catalog = adapters.adapter_catalog()
        self.assertEqual(catalog['status'], 'partial')
        self.assertIn('adapter removed', catalog['reason'])
        info = {'adapters': [{'adapter': f'{_B}_phys_0'}, {'adapter': f'{_A}_phys_0'}]}
        adapters.annotate_adapters(info, catalog)
        self.assertEqual(info['adapters'][0]['name'], 'Integrated')
        self.assertNotIn('name', info['adapters'][1])
