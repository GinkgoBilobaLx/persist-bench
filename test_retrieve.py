import datetime as dt,io,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
import review,retrieve

class RetrievalTests(unittest.TestCase):
    def fixture(self,folder):
        source=Path(folder)/'review';source.mkdir();(source/'images').mkdir()
        stream=io.BytesIO();Image.new('RGB',(12,12),'red').save(stream,format='JPEG');data=stream.getvalue()
        row=dict(uid='uid1',event_key='event1',image_id='123',sequence_id='old-seq',offset=-2,target_name='比格披萨',
                 image_lon=13.,image_lat=52.,poi_lon=13.001,poi_lat=52.001,captured_at='2020-01-01T00:00:00+00:00',
                 change_time='2021-01-01T00:00:00+00:00',local_path='images/123.jpg',dataset_repo='a/b',dataset_revision='abc',
                 archive_path='batch.tar',archive_member='images/123.jpg',archive_url='https://huggingface.co/fixture')
        row['uid']=review.digest(('\0'.join([row['dataset_repo'],row['dataset_revision'],row['event_key'],row['image_id']])).encode())
        (source/'images/123.jpg').write_bytes(data);(source/'input.jsonl').write_text(json.dumps(row)+'\n')
        request=review.build_request(review.load_prompt(),row['target_name'],data,'test')
        request['messages'][1]['content'][1]['image_url']['url']='sha256:'+review.digest(data)
        c=review.ledger(source)
        c.execute('INSERT INTO attempts(run_hash,uid,status,started_at,positive,ocr_text,raw_output,image_sha256,request_json) VALUES(?,?,?,?,?,?,?,?,?)',
                  ('run',row['uid'],'ok',review.now(),1,'比格','[支持][比格]',review.digest(data),json.dumps(request)));c.commit();c.close()
        return source,row,data

    def test_same_positive_noncenter_image_recovered_then_new_window(self):
        with tempfile.TemporaryDirectory() as folder:
            source,row,data=self.fixture(folder);out=Path(folder)/'retrieval'
            anchors=retrieve.positive_anchors(source,out)
            self.assertEqual(len(anchors),1);a=anchors[0]
            self.assertEqual(a['old_image']['image_id'],'123');self.assertEqual(a['old_image']['offset'],-2)
            self.assertEqual((out/a['old_image']['image_path']).read_bytes(),data)
            self.assertEqual(a['old_image']['geometry'],[13.,52.])
            class Client:
                def candidates(self,a,r):return [dict(image_id='5',sequence_id='newseq',distance_to_old_anchor_m=0)]
                def sequence(self,s):return [str(i) for i in range(11)]
                def metadata(self,keys):return {k:dict(id=k,sequence='newseq',camera_type='perspective',is_pano=False,
                       captured_at=1640995200000+int(k)*1000,geometry={'coordinates':[13.,52.]},thumb_2048_url='unused') for k in keys}
                def image(self,item):return data
            record=retrieve.collect_new(a,out,Client())
            self.assertEqual(record['status'],'complete')
            self.assertEqual([f['offset'] for f in record['new_trajectory']['frames']],list(range(-5,6)))
            self.assertEqual(len(record['new_trajectory']['frames']),11)
            retrieve.export_pairs(out,[record],[])
            self.assertTrue((out/'pairs.csv').exists())
            self.assertEqual(retrieve.collect_new(a,out,Client()),record)

    def test_tampered_image_or_target_cannot_be_recovered(self):
        with tempfile.TemporaryDirectory() as folder:
            source,row,data=self.fixture(folder)
            (source/row['local_path']).write_bytes(b'wrong image')
            with self.assertRaises(ValueError):retrieve.positive_anchors(source,Path(folder)/'out')
            (source/row['local_path']).write_bytes(data)
            row['target_name']='changed name';(source/'input.jsonl').write_text(json.dumps(row)+'\n')
            with self.assertRaises(ValueError):retrieve.positive_anchors(source,Path(folder)/'out2')

    def test_earlier_negative_never_selected(self):
        with tempfile.TemporaryDirectory() as folder:
            source,row,data=self.fixture(folder)
            with review.ledger(source) as c:c.execute("UPDATE attempts SET positive=0,ocr_text='',raw_output='[不支持]'")
            self.assertEqual(retrieve.positive_anchors(source,Path(folder)/'out'),[])

    def test_time_projection_radius_and_nearest_ranking(self):
        a=dict(event={'change_time':'2021-01-01T00:00:00+00:00'},old_image={'geometry':[13.,52.]})
        def item(key,lon=13.,time=1640995200000,typ='perspective'):
            return dict(id=key,sequence='seq',geometry={'coordinates':[lon,52.]},captured_at=time,camera_type=typ,is_pano=False,thumb_2048_url='x')
        ranked=retrieve.rank_candidates([item('far',13.0005),item('nearest'),item('old',time=1577836800000),item('fish',typ='fisheye'),item('outside',14.)],a)
        self.assertEqual([x['image_id'] for x in ranked],['nearest','far'])
        keys=[str(i) for i in range(11)];metadata={k:item(k) for k in keys}
        center=dict(image_id='5',sequence_id='seq')
        self.assertEqual(len(retrieve.validate_window(center,keys,metadata,a['event']['change_time'])[0]),11)
        metadata['0']['camera_type']='spherical'
        with self.assertRaises(ValueError):retrieve.validate_window(center,keys,metadata,a['event']['change_time'])
        metadata['0']=item('0',time=1577836800000)
        with self.assertRaises(ValueError):retrieve.validate_window(center,keys,metadata,a['event']['change_time'])

    def test_remote_fallback_still_checks_actual_api_image_hash(self):
        with tempfile.TemporaryDirectory() as folder:
            source,row,data=self.fixture(folder);(source/row['local_path']).unlink();out=Path(folder)/'out'
            def fake_download(staging):
                target=staging/'images'/'123.jpg';target.parent.mkdir();target.write_bytes(data)
            with patch.object(review,'download_input',side_effect=fake_download):
                a=retrieve.positive_anchors(source,out)[0]
            self.assertEqual((out/a['old_image']['image_path']).read_bytes(),data)

if __name__=='__main__':unittest.main()
