import copy
import json
import unittest
from datetime import datetime
from cot_logic import DEFAULT_CONFIG, time_range, exht_range, exht_params, export_body

class ExHTTests(unittest.TestCase):
    def test_disabled_payload_unchanged(self):
        c=copy.deepcopy(DEFAULT_CONFIG['intra']); cot=c['cots'][0]
        beg,end=time_range('2026-11-28',c,cot)
        for enabled in (False,None):
            cot.update(exht_enabled=enabled,exht_start='00:00',exht_end='14:55')
            self.assertIsNone(exht_range('2026-11-28',c,cot))
            self.assertEqual(export_body(beg,end,c['channels'],exht_range('2026-11-28',c,cot)),export_body(beg,end,c['channels']))
        self.assertNotIn('beg_cut_off_time',json.loads(export_body(beg,end,c['channels'])['extra_data']))

    def test_enabled_only_adds_two_fields(self):
        c=copy.deepcopy(DEFAULT_CONFIG['intra']); cot=c['cots'][0]
        cot.update(exht_enabled=True,exht_start='00:00',exht_end='14:55')
        beg,end=time_range('2026-11-28',c,cot)
        original=export_body(beg,end,c['channels']); result=export_body(beg,end,c['channels'],exht_range('2026-11-28',c,cot))
        extra=json.loads(result['extra_data'])
        self.assertEqual(extra.pop('beg_cut_off_time'),1795798800)
        self.assertEqual(extra.pop('end_cut_off_time'),1795852500)
        self.assertEqual(extra,json.loads(original['extra_data']))
        self.assertEqual((result['export_module'],result['task_type']),(2,722))
        self.assertIsNone(exht_range('2026-11-28',c,c['cots'][1]))

    def test_midnight_and_ck(self):
        for key,expected in [('intra',(datetime(2026,11,28,18),datetime(2026,11,29,4))),('spxck',(datetime(2026,11,27,18),datetime(2026,11,28,4)))]:
            c=copy.deepcopy(DEFAULT_CONFIG[key]);cot=c['cots'][0]
            cot.update(exht_enabled=True,exht_start='18:00',exht_end='04:00')
            self.assertEqual(exht_range('2026-11-28',c,cot),expected)

    def test_config_roundtrip(self):
        c=copy.deepcopy(DEFAULT_CONFIG['aha']);c['cots'][1].update(exht_enabled=True,exht_start='13:00',exht_end='15:00')
        saved=json.loads(json.dumps(c)); self.assertEqual(saved,c)
        self.assertIsNone(exht_range('2026-11-28',saved,saved['cots'][0]))
        self.assertEqual(exht_range('2026-11-28',saved,saved['cots'][1]),(datetime(2026,11,28,13),datetime(2026,11,28,15)))
    def test_all_carriers_off_matches_legacy_for_custom_and_overnight_times(self):
        for key,carrier in DEFAULT_CONFIG.items():
            for cot in carrier['cots']:
                for day in ('2026-11-28','2026-12-31','2027-01-01'):
                    for custom in (False,True):
                        saved=copy.deepcopy(cot)
                        if custom: saved.update(start='00:00',end='13:30')
                        saved.update(exht_enabled=False,exht_start='18:00',exht_end='04:00')
                        beg,end=time_range(day,carrier,saved)
                        a,b=int(beg.timestamp()),int(end.timestamp())
                        expected=dict(beg_ctime=a,end_ctime=b,channel_id_list=list(carrier['channels']),from_listpage=1,include_sku_list=1,order_type=0,date_ref=0,time_from=a,time_to=b)
                        actual=export_body(beg,end,carrier['channels'],exht_range(day,carrier,saved))
                        self.assertEqual(actual,dict(export_module=2,task_type=722,extra_data=json.dumps(expected,separators=(',',':'))))

    def test_only_boolean_true_enables_exht(self):
        c=copy.deepcopy(DEFAULT_CONFIG['intra']);cot=c['cots'][0]
        for value in (False,None,'false','0',0,'true'):
            cot['exht_enabled']=value
            self.assertIsNone(exht_range('2026-11-28',c,cot))

if __name__=='__main__':unittest.main()
