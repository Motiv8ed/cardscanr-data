"""Immutable, separately credentialed R2 artwork publisher.

Default mode is a read-only preflight. An explicit approved plan SHA is
required for uploads. Never use shared catalogue credentials.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import urllib.request

BUCKET = "cardscanr-card-images"
CDN = "https://cardscanr-images.andygore149.workers.dev/"
RIGHTS = {"scrydex_written_authorization_2026-10-07"}
MAX_BYTES = 4 * 1024 * 1024
MAX_CARDS = 500

def require(condition, message):
    if not condition:
        raise ValueError(message)

def digest(data):
    return hashlib.sha256(data).hexdigest()

def checked_bytes(asset):
    path = Path(asset["path"])
    with path.open("rb") as f:
        data = f.read(MAX_BYTES + 1)
    require(0 < len(data) <= MAX_BYTES and len(data) == asset["bytes"], "asset size mismatch")
    require(digest(data) == asset["sha256"], "asset SHA256 mismatch")
    require(data[:4] == b"RIFF" and data[8:12] == b"WEBP", "asset is not WebP")
    return data

def validate_plan(raw):
    plan = json.loads(raw)
    rows = plan["rows"]
    require(0 < len(rows) <= MAX_CARDS and plan["count"] == len(rows), "invalid bounded plan")
    seen = set()
    keys = set()
    for row in rows:
        cid = row["id"]
        require(cid not in seen and row["rightsBasis"] in RIGHTS, "duplicate identity or unapproved rights")
        seen.add(cid)
        require(row["language"] in ("en", "jp"), "unsupported language")
        require(set(row["assets"]) == {"thumb", "display"}, "missing asset pair")
        for kind, asset in row["assets"].items():
            key = asset["key"]
            sha = asset["sha256"]
            require(re.fullmatch(r"[0-9a-f]{64}", sha) is not None, "invalid hash")
            require(re.fullmatch(r"cards/(en|jp)/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[0-9a-f]{64}/(thumb|display)\.webp", key) is not None, "invalid object key")
            require(key.startswith("cards/" + row["language"] + "/") and "/../" not in key and "/./" not in key, "invalid object scope")
            require(key.endswith("/" + sha + "/" + kind + ".webp"), "nonimmutable key")
            require(asset["url"] == CDN + key and key not in keys, "invalid or duplicate CDN object")
            keys.add(key)
            checked_bytes(asset)
    return rows

def new_client():
    import boto3
    from botocore.config import Config
    # Dedicated profile deliberately cannot fall back to shared catalogue config.
    profile = Path(os.environ["LOCALAPPDATA"]) / "CardScanR" / "Secrets" / "artwork-r2.local.json"
    cfg = json.loads(profile.read_text(encoding="utf-8-sig"))
    require(cfg["r2Bucket"] == BUCKET, "wrong bucket profile")
    require(re.fullmatch(r"https://[a-f0-9]{32}\.r2\.cloudflarestorage\.com", cfg["r2S3Endpoint"]) is not None, "invalid R2 endpoint")
    return boto3.client("s3", endpoint_url=cfg["r2S3Endpoint"], aws_access_key_id=cfg["r2AccessKeyId"],
                        aws_secret_access_key=cfg["r2SecretAccessKey"], region_name="auto",
                        config=Config(signature_version="s3v4", connect_timeout=10, read_timeout=30,
                                      retries={"max_attempts": 2, "mode": "standard"}))

def code(exc):
    return str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))

def preflight(client):
    client.list_objects_v2(Bucket=BUCKET, MaxKeys=1)
    try:
        client.list_objects_v2(Bucket="cardscanr-catalog", MaxKeys=1)
    except Exception as exc:
        require(code(exc) in ("403", "AccessDenied", "Forbidden"), "catalogue isolation not verified")
    else:
        raise ValueError("profile unexpectedly has catalogue access")

def get_existing(client, asset):
    response = client.get_object(Bucket=BUCKET, Key=asset["key"])
    with response["Body"] as body:
        data = body.read(MAX_BYTES + 1)
    require(len(data) == asset["bytes"] and digest(data) == asset["sha256"], "existing object differs")
    return True

def cdn_verify(asset):
    request = urllib.request.Request(asset["url"], headers={"User-Agent":"CardScanR artwork verifier", "Cache-Control":"no-cache"})
    with urllib.request.urlopen(request, timeout=25) as response:
        require(response.status == 200 and response.headers.get_content_type() == "image/webp", "CDN content not ready")
        data = response.read(MAX_BYTES + 1)
        require(len(data) == asset["bytes"] and digest(data) == asset["sha256"], "CDN object differs")

def process_asset(client, asset, apply=False, verify=cdn_verify):
    data = checked_bytes(asset)
    uploaded = False
    try:
        get_existing(client, asset)
    except Exception as exc:
        if code(exc) not in ("404", "NoSuchKey", "NotFound"):
            raise
        if not apply:
            return {"status":"needs_upload", "uploaded":False, "cdnVerified":False}
        try:
            client.put_object(Bucket=BUCKET, Key=asset["key"], Body=data,
                              ContentType="image/webp", CacheControl="public, max-age=31536000, immutable",
                              IfNoneMatch="*")
            uploaded = True
        except Exception as err:
            if code(err) not in ("412", "PreconditionFailed"):
                raise
        get_existing(client, asset)
    verify(asset)
    return {"status":"verified", "uploaded":uploaded, "cdnVerified":True}

def run(plan_path, receipt_path, approved_sha=None, limit=None, client=None):
    raw = plan_path.read_bytes()
    sha = digest(raw)
    rows = validate_plan(raw)
    require(approved_sha is None or approved_sha == sha, "approved plan hash mismatch")
    require(limit is None or 1 <= limit <= len(rows), "invalid limit")
    selected = rows[:limit]
    require(not receipt_path.exists(), "receipt already exists; select a fresh receipt")
    client = client if client is not None else new_client()
    preflight(client)
    result = {"planSHA256":sha, "apply":approved_sha is not None, "count":len(selected), "verified":0, "uploads":0, "rows":[]}
    # Sequential by design: stop whole batch on a denied credential, collision or failed verification.
    try:
        for row in selected:
            entry = {"id":row["id"], "assets":{}, "ok":False}
            result["rows"].append(entry)
            for kind, asset in row["assets"].items():
                status = process_asset(client, asset, apply=approved_sha is not None)
                entry["assets"][kind] = {**status, **{k:asset[k] for k in ("key","url","sha256")}}
                result["uploads"] += int(status["uploaded"])
            entry["ok"] = all(a["cdnVerified"] for a in entry["assets"].values())
            result["verified"] += int(entry["ok"])
            if len(result["rows"]) % 25 == 0:
                print("processed",len(result["rows"]),"verified",result["verified"],flush=True)
    except Exception as exc:
        result["errorType"] = type(exc).__name__
        result["errorCode"] = code(exc)
        raise
    finally:
        result["processed"] = len(result["rows"])
        with receipt_path.open("x", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
    return result

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan",type=Path,required=True)
    parser.add_argument("--receipt",type=Path,required=True)
    parser.add_argument("--approved-plan-sha", help="Explicit release approval for the exact plan bytes; otherwise read-only")
    parser.add_argument("--limit",type=int)
    args = parser.parse_args()
    try:
        result = run(args.plan,args.receipt,args.approved_plan_sha,args.limit)
        print(json.dumps({k:v for k,v in result.items() if k!="rows"}),flush=True)
        return 0 if result["verified"] == result["count"] else 2
    except Exception as exc:
        print("Stopped:",type(exc).__name__, code(exc),flush=True)
        return 1

if __name__=="__main__":
    raise SystemExit(main())
