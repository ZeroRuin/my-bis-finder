import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import update_wiki_data as updater

class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.rows = {
            'equipment': [{'id':1,'name':'Item','slot':'weapon','speed':4,'bonuses':dict.fromkeys(('str','ranged_str','magic_str','prayer'),0),'offensive':dict.fromkeys(('stab','slash','crush','magic','ranged'),0),'defensive':dict.fromkeys(('stab','slash','crush','magic','ranged'),0)}],
            'monsters': [{'id':1,'name':'Monster','skills':dict.fromkeys(('atk','def','str','hp','ranged','magic'),1),'defensive':dict.fromkeys(('stab','slash','crush','magic','light','standard','heavy','flat_armour'),0),'attributes':[],'immunities':{}}],
            'spells': [{'name':'Spell','max_hit':1,'spellbook':'standard'}]}

    def scenario(self, incoming, date='2026-10-09', fails=False, overrides=None):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);directory=root/'src/main/resources/wiki-data';directory.mkdir(parents=True)
            for kind,rows in self.rows.items(): (directory/(kind+'.json')).write_text(json.dumps(rows))
            manifest={'dataSnapshotDate':'2026-09-13','counts':dict.fromkeys(updater.FILES,1),'sha256':{}}
            if overrides:manifest['localOverrides']={'monsters.json':{'records':overrides}}
            (directory/'manifest.json').write_text(json.dumps(manifest))
            slayer = directory.parent / 'slayer-data'
            slayer.mkdir()
            digest = hashlib.sha256((directory / 'monsters.json').read_bytes()).hexdigest()
            review = {'combatSourceSha256': digest, 'rows': [{'id': 1, 'name': 'Monster', 'eligible': True}]}
            (slayer / 'reviewed-locations.json').write_text(json.dumps(review))
            (slayer / 'restricted-location-matches.json').write_text(json.dumps(
                {'combatSourceSha256': digest, 'rows': [{'name': 'Monster', 'catalogueIds': [1]}]}))
            (slayer / 'konar-target-rules.json').write_text(json.dumps(
                {'tasks': {'Monsters': {'Area': [{'name': 'Other'}]}}}))
            before = {p: p.read_bytes() for p in directory.parent.rglob('*.json')}
            def fetch(url):
                if '/commits/main' in url:return json.dumps({'sha':'a'*40}).encode()
                if '/commits?' in url:return json.dumps([{'commit':{'committer':{'date':date+'T00:00:00Z'}}}]).encode()
                kind=url.rsplit('/',1)[-1][:-5];return json.dumps(incoming[kind]).encode()
            with patch.object(updater,'fetch',fetch),patch.dict('os.environ',{'WIKI_UPDATE_REPORT':str(root/'report.md'),'GITHUB_OUTPUT':str(root/'output'),'GITHUB_STEP_SUMMARY':str(root/'summary')},clear=True):
                if fails:
                    with self.assertRaises(ValueError):updater.run(root)
                    self.assertEqual(before, {p: p.read_bytes() for p in directory.parent.rglob('*.json')})
                    return
                changed=updater.run(root)
            if (directory / 'monsters.json').read_bytes() != before[directory / 'monsters.json']:
                digest = hashlib.sha256((directory / 'monsters.json').read_bytes()).hexdigest()
                for name in ('reviewed-locations', 'restricted-location-matches', 'konar-targets'):
                    pack = json.loads((slayer / (name + '.json')).read_text())
                    self.assertEqual(pack['combatSourceSha256'], digest)
                    if name == 'konar-targets':
                        self.assertEqual(pack['tasks']['Monsters']['Area'][0]['automaticIds'], [2])
                    else:
                        self.assertEqual(pack['rows'], json.loads(before[slayer / (name + '.json')])['rows'])
            self.monsters=json.loads((directory/'monsters.json').read_text())
            return changed,json.loads((directory/'manifest.json').read_text()),json.loads((directory/'equipment.json').read_text())

    def test_identical_no_update(self):self.assertFalse(self.scenario(self.rows)[0])
    def test_format_and_order_ignored(self):self.assertTrue(updater.equivalent([{'a':1,'b':2}], [{'b':2,'a':1}]))
    def test_changed_updates_hash_and_provenance(self):
        new=copy.deepcopy(self.rows);new['equipment'][0]['speed']=5
        changed,manifest,rows=self.scenario(new)
        self.assertTrue(changed);self.assertEqual(rows[0]['speed'],5)
        self.assertEqual(manifest['importBaselineDates']['spells.json'],'2026-09-13')
        self.assertEqual(len(manifest['sha256']['equipment.json']),64)
    def test_older_upstream_not_imported(self):
        new=copy.deepcopy(self.rows);new['equipment'][0]['speed']=5
        self.assertFalse(self.scenario(new,'2026-09-02')[0])
    def test_failure_after_first_file_does_not_write(self):
        new=copy.deepcopy(self.rows);new['equipment'][0]['speed']=5;new['spells']=[]
        self.scenario(new,fails=True)
    def test_missing_numeric_field_rejected(self):
        new=copy.deepcopy(self.rows);del new['monsters'][0]['defensive']['heavy']
        self.scenario(new,fails=True)

    def test_unrelated_monster_update_preserves_reviews_and_rebuilds_konar(self):
        self.rows['monsters'][0]['level'] = 1
        self.rows['monsters'].append(dict(copy.deepcopy(self.rows['monsters'][0]), id=2, name='Other'))
        new = copy.deepcopy(self.rows)
        new['monsters'][1]['skills']['hp'] = 2
        self.assertTrue(self.scenario(new)[0])

    def test_changed_reviewed_profile_blocks_all_writes(self):
        new = copy.deepcopy(self.rows)
        new['monsters'][0]['skills']['hp'] = 2
        new['equipment'][0]['speed'] = 5
        self.scenario(new, fails=True)

    def test_new_variant_of_reviewed_species_needs_review(self):
        self.rows['monsters'].extend(dict(self.rows['monsters'][0], id=i, name=f'Other {i}')
                                     for i in range(2, 6))
        new = copy.deepcopy(self.rows)
        new['monsters'].append(dict(new['monsters'][0], id=6))
        self.scenario(new, fails=True)

    def override_rows(self):
        # Hand-entered game update: bundled HP 9, published data still 1.
        self.rows['monsters'][0]['level'] = 1
        self.rows['monsters'].append(dict(copy.deepcopy(self.rows['monsters'][0]), id=2, name='Other', version=''))
        self.rows['monsters'][1]['skills']['hp'] = 9
        return [{'id': 2, 'name': 'Other', 'version': '', 'field': 'skills.hp', 'upstream': 1, 'value': 9}]

    def test_local_override_kept_while_published_data_lags(self):
        overrides = self.override_rows()
        new = copy.deepcopy(self.rows)
        new['monsters'][1]['skills']['hp'] = 1
        changed, manifest, _ = self.scenario(new, overrides=overrides)
        self.assertFalse(changed)
        self.assertEqual(manifest['localOverrides']['monsters.json']['records'], overrides)

    def test_local_override_survives_an_unrelated_update(self):
        overrides = self.override_rows()
        new = copy.deepcopy(self.rows)
        new['monsters'][1]['skills']['hp'] = 1
        new['equipment'][0]['speed'] = 5
        changed, manifest, rows = self.scenario(new, overrides=overrides)
        self.assertTrue(changed and rows[0]['speed'] == 5)
        self.assertEqual(self.monsters[1]['skills']['hp'], 9)
        self.assertEqual(manifest['localOverrides']['monsters.json']['records'], overrides)

    def test_local_override_retired_when_published_data_matches(self):
        overrides = self.override_rows()
        changed, manifest, _ = self.scenario(copy.deepcopy(self.rows), overrides=overrides)
        self.assertTrue(changed)
        self.assertNotIn('localOverrides', manifest)

    def test_unexpected_published_value_blocks_override(self):
        overrides = self.override_rows()
        new = copy.deepcopy(self.rows)
        new['monsters'][1]['skills']['hp'] = 5
        self.scenario(new, fails=True, overrides=overrides)


class IncrementalJsonTests(unittest.TestCase):
    def render(self, kind, original, incoming):
        output = updater.incremental_json(kind, original, incoming)
        self.assertTrue(updater.equivalent(json.loads(output), incoming))
        return output

    def test_append_retains_original_crlf_bytes_and_no_final_newline(self):
        original = b'[\r\n  {\r\n    "id": 1,\r\n    "name": "Existing"\r\n  }\r\n]'
        incoming = json.loads(original) + [{'id': 2, 'name': 'New'}]
        output = self.render('equipment', original, incoming)
        self.assertTrue(output.startswith(original[:-3] + b',\r\n'))
        self.assertEqual(output.count(b'\n'), output.count(b'\r\n'))
        self.assertTrue(output.endswith(b'\r\n]'))

    def test_upstream_reorder_does_not_move_unchanged_records(self):
        original = b'[\n  {"id":1,"name":"First"},\n  { "id":2, "name":"Second" }\n]\n'
        rows = json.loads(original)
        self.assertEqual(self.render('equipment', original, rows[::-1]), original)

    def test_updated_stats_stay_in_place_and_other_record_is_verbatim(self):
        original = b'[\n  {"id":1,"speed":4},\n  { "id":2, "speed":5 }\n]\n'
        rows = json.loads(original)
        rows[0]['speed'] = 3
        rows.reverse()
        output = self.render('equipment', original, rows)
        self.assertEqual(json.loads(output)[0]['speed'], 3)
        self.assertIn(b'{ "id":2, "speed":5 }', output)

    def test_duplicate_id_exact_match_precedes_changed_identity(self):
        original = b'[{"id":1,"version":"","hp":10}, {"id":1,"version":"","hp":20}]'
        rows = [{'id':1,'version':'','hp':20}, {'id':1,'version':'','hp':11}]
        output = self.render('monsters', original, rows)
        self.assertEqual([r['hp'] for r in json.loads(output)], [11,20])
        self.assertIn(b'{"id":1,"version":"","hp":20}', output)

    def test_variants_and_identical_duplicates_are_preserved(self):
        original = b'[{"id":1,"version":"A"}, {"id":1,"version":"B"}, {"id":1,"version":"A"}]'
        rows = json.loads(original)
        self.assertEqual(self.render('monsters', original, rows[::-1]), original)
        rows.pop()
        self.assertEqual(len(json.loads(self.render('monsters', original, rows))), 2)

    def test_genuine_removal_does_not_rewrite_remaining_record(self):
        original = b'[\n  {"id":1},\n  { "id":2 }\n]\n'
        self.assertEqual(self.render('equipment', original, [{'id':2}]), b'[\n  { "id":2 }\n]\n')

    def test_spell_identity_includes_spellbook_and_preserves_unicode(self):
        original = '[{"name":"Éther","spellbook":"standard","max_hit":1}]'.encode()
        rows = json.loads(original) + [{'name':'Éther','spellbook':'ancient','max_hit':2}]
        output = self.render('spells', original, rows)
        self.assertTrue(output.startswith(original[:-1]))
        self.assertEqual(len(json.loads(output)), 2)

    def test_numeric_representation_change_is_not_silently_discarded(self):
        output = self.render('equipment', b'[{"id":1,"weight":1}]', [{'id':1,'weight':1.0}])
        self.assertIn(b'1.0', output)


if __name__=='__main__':unittest.main()
