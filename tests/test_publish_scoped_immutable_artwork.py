import copy, io, json, pathlib, sys, tempfile, unittest
from unittest.mock import patch
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]/"tools"))
import publish_scoped_immutable_artwork as p

class Error(Exception):
    def __init__(self, code):
        self.response={"Error":{"Code":code}}

class S3:
    def __init__(self, data=None, error=None, race=False, wide=False):
        self.data=data
        self.error=error
        self.race=race
        self.wide=wide
        self.puts=[]
    def list_objects_v2(self, Bucket, MaxKeys):
        if Bucket!=p.BUCKET and not self.wide:
            raise Error("AccessDenied")
        return {}
    def get_object(self, **kwargs):
        if self.error: raise Error(self.error)
        if self.data is None: raise Error("NoSuchKey")
        return {"Body":io.BytesIO(self.data)}
    def put_object(self, **kwargs):
        self.puts.append(kwargs)
        self.data=kwargs["Body"]
        if self.race: raise Error("PreconditionFailed")

class Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir=pathlib.Path(self.temp.name)
        self.data=b"RIFF"+b"\x00"*4+b"WEBP"+b"test bytes"
        self.path=self.dir/"a.webp"
        self.path.write_bytes(self.data)
        sha=p.digest(self.data)
        self.assets={}
        for kind in ("thumb","display"):
            key=f"cards/en/set/card/{sha}/{kind}.webp"
            self.assets[kind]={"path":str(self.path),"sha256":sha,"bytes":len(self.data),"key":key,"url":p.CDN+key}
        self.plan={"count":1,"rows":[{"id":"test","language":"en","rightsBasis":next(iter(p.RIGHTS)),"assets":self.assets}]}
    def test_plan(self):
        self.assertEqual(len(p.validate_plan(json.dumps(self.plan))),1)
    def test_invalid_rights(self):
        self.plan["rows"][0]["rightsBasis"]="unknown"
        with self.assertRaises(ValueError): p.validate_plan(json.dumps(self.plan))
    def test_wrong_url(self):
        self.assets["thumb"]["url"]="https://example.invalid"
        with self.assertRaises(ValueError): p.validate_plan(json.dumps(self.plan))
    def test_modified_file(self):
        self.path.write_bytes(b"corrupt")
        with self.assertRaises(ValueError): p.validate_plan(json.dumps(self.plan))
    def test_readonly_missing(self):
        s=S3()
        result=p.process_asset(s,self.assets["thumb"],verify=lambda _:None)
        self.assertEqual(result["status"],"needs_upload")
        self.assertEqual(s.puts,[])
    def test_existing(self):
        s=S3(self.data)
        result=p.process_asset(s,self.assets["thumb"],True,lambda _:None)
        self.assertTrue(result["cdnVerified"])
        self.assertEqual(s.puts,[])
    def test_conditional_put(self):
        s=S3()
        result=p.process_asset(s,self.assets["thumb"],True,lambda _:None)
        self.assertTrue(result["uploaded"])
        self.assertEqual(s.puts[0]["IfNoneMatch"],"*")
    def test_race_verifies(self):
        s=S3(race=True)
        result=p.process_asset(s,self.assets["thumb"],True,lambda _:None)
        self.assertFalse(result["uploaded"])
        self.assertTrue(result["cdnVerified"])
    def test_denied_no_retry(self):
        s=S3(error="AccessDenied")
        with self.assertRaises(Error): p.process_asset(s,self.assets["thumb"],True,lambda _:None)
        self.assertEqual(s.puts,[])
    def test_existing_mismatch(self):
        s=S3(b"incorrect")
        with self.assertRaises(ValueError): p.process_asset(s,self.assets["thumb"],True,lambda _:None)
        self.assertEqual(s.puts,[])
    def test_cdn_mismatch(self):
        def fail(_): raise ValueError("CDN mismatch")
        with self.assertRaises(ValueError): p.process_asset(S3(self.data),self.assets["thumb"],False,fail)
    def test_scope(self):
        p.preflight(S3())
        with self.assertRaises(ValueError): p.preflight(S3(wide=True))
    def test_plan_approval(self):
        path=self.dir/"plan.json";path.write_text(json.dumps(self.plan))
        with self.assertRaises(ValueError):p.run(path,self.dir/"receipt.json","bad",client=S3())
    def test_fail_closed_receipt(self):
        path=self.dir/"plan.json";path.write_text(json.dumps(self.plan))
        receipt=self.dir/"receipt.json"
        s=S3(error="AccessDenied")
        with self.assertRaises(Error):p.run(path,receipt,client=s)
        result=json.loads(receipt.read_text())
        self.assertEqual(result["verified"],0)
        self.assertEqual(result["uploads"],0)
        self.assertEqual(result["errorCode"],"AccessDenied")

if __name__=="__main__": unittest.main()
