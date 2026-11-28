import base64,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import review

class PolicyTests(unittest.TestCase):
    def test_unchanged_prompt_one_image_one_name_no_history(self):
        prompt=review.load_prompt();name='Tamcke';image=b'original-image-bytes'
        body=review.build_request(prompt,name,image,'vision-model')
        self.assertEqual(len(body['messages']),2)
        self.assertEqual(body['messages'][0],{'role':'system','content':review.PROMPT.read_text()})
        user=body['messages'][1]
        self.assertEqual(user['role'],'user');self.assertEqual(len(user['content']),2)
        self.assertEqual(user['content'][0],{'type':'text','text':name})
        self.assertEqual(base64.b64decode(user['content'][1]['image_url']['url'].split(',')[1]),image)
        self.assertNotIn('tools',body)
        self.assertNotIn('previous_response_id',body)

    def test_exact_output_and_unreadable_fragment(self):
        self.assertEqual(review.parse_result('[支持][比*披萨]'),(True,'比*披萨'))
        self.assertEqual(review.parse_result('[不支持]'),(False,''))
        for s in ['[支持][***]','Explanation: [不支持]',' [不支持]','[支持][]','[支持][a][b]']:
            with self.assertRaises(ValueError):review.parse_result(s)

    def test_projection_guard_checks_neighbors(self):
        fs=[dict(image_id=str(i),offset=i-5,geometry=[13,52],captured_at='2020',camera_type='perspective',is_pano=False,path=f'{i}.jpg') for i in range(11)]
        rec=dict(event_key='e',event=dict(old_name='Test',poi_lat=52,poi_lon=13,change_time='2021'),old_trajectories=[dict(center={'sequence_id':'s'},frames=fs)])
        self.assertEqual(len(list(review.frame_rows(rec,'repo','sha','b.tar',{0}))),1)
        fs[0]['camera_type']='fisheye'
        with self.assertRaises(ValueError):list(review.frame_rows(rec,'repo','sha','b.tar',{0}))

    def test_three_call_lifetime_budget_and_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            out=Path(folder);(out/'images').mkdir()
            rows=[]
            for i in range(5):
                (out/'images'/f'{i}.jpg').write_bytes(b'jpeg')
                rows.append(dict(uid=str(i),image_id=str(i),target_name='store',local_path=f'images/{i}.jpg',image_lat=1,image_lon=2))
            (out/'input.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
            cfg=out/'config.json';cfg.write_text(json.dumps(dict(base_url='https://example.test/v1',model='test',max_calls=3)))
            args=type('Args',(),dict(output=folder,config=str(cfg)))
            class Response:
                ok=True
                def json(self):return dict(choices=[dict(message={'content':'[不支持]'},finish_reason='stop')])
            with patch.object(review,'api_key',return_value='test-secret'),patch.object(review.requests,'post',return_value=Response()) as post:
                review.review(args);self.assertEqual(post.call_count,3)
                review.review(args);self.assertEqual(post.call_count,3)
                cfg.write_text(json.dumps(dict(base_url='https://example.test/v1',model='changed',max_calls=3)))
                review.review(args);self.assertEqual(post.call_count,3)
            self.assertEqual(json.loads((out/'summary.json').read_text())['negative'],3)
            self.assertEqual(json.loads((out/'summary.json').read_text())['pending'],2)

    def test_positive_ocr_export_and_original_gps(self):
        with tempfile.TemporaryDirectory() as folder:
            out=Path(folder);(out/'image.jpg').write_bytes(b'jpeg')
            row=dict(uid='case-image',image_id='123',target_name='比格披萨',local_path='image.jpg',image_lat=52.1,image_lon=13.2,poi_lat=52.11,poi_lon=13.22)
            (out/'input.jsonl').write_text(json.dumps(row)+'\n')
            cfg=out/'config.json';cfg.write_text(json.dumps(dict(base_url='https://example.test',model='test',max_calls=3)))
            args=type('Args',(),dict(output=folder,config=str(cfg)))
            class Response:
                ok=True
                def json(self):return dict(choices=[dict(message={'content':'[支持][比*披萨]'},finish_reason='stop')])
            with patch.object(review,'api_key',return_value='secret'),patch.object(review.requests,'post',return_value=Response()):
                review.review(args)
            r=json.loads((out/'results.jsonl').read_text())
            self.assertEqual(r['positive'],1);self.assertEqual(r['ocr_text'],'比*披萨')
            self.assertEqual((r['image_lat'],r['image_lon'],r['poi_lat'],r['poi_lon']),(52.1,13.2,52.11,13.22))
            self.assertTrue((out/'results.csv').exists());self.assertTrue((out/'review.html').exists())

    def test_prompt_tampering_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            changed=Path(folder)/'prompt.txt';changed.write_text(review.PROMPT.read_text()+'Extra instruction')
            with patch.object(review,'PROMPT',changed):
                with self.assertRaises(ValueError):review.load_prompt()

    def test_failure_not_negative_and_billing_halts(self):
        with tempfile.TemporaryDirectory() as folder:
            out=Path(folder);(out/'images').mkdir();(out/'images'/'a.jpg').write_bytes(b'jpg')
            rows=[dict(uid=str(i),image_id=str(i),target_name='a',local_path='images/a.jpg',image_lat=1,image_lon=2) for i in range(3)]
            (out/'input.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
            cfg=out/'config.json';cfg.write_text(json.dumps(dict(base_url='https://example.test',model='test',max_calls=3)))
            args=type('Args',(),dict(output=folder,config=str(cfg)))
            response=type('Response',(),dict(ok=False,status_code=402))()
            with patch.object(review,'api_key',return_value='secret'),patch.object(review.requests,'post',return_value=response) as post:
                review.review(args);self.assertEqual(post.call_count,1)
            result=json.loads((out/'results.jsonl').read_text().splitlines()[0])
            self.assertIsNone(result['positive']);self.assertEqual(result['error'],'HTTP 402')

if __name__=='__main__':unittest.main()
