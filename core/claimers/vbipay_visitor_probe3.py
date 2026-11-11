import asyncio,json,re,time
from pathlib import Path
async def read_visitor(page,tm):
 tm['clicked']=time.time();tm['challenge_failed']=True
 result={'state':'unavailable'}
 try:
  await asyncio.wait_for(page.wait_for_function("!!localStorage.getItem('device_fingerprint')",timeout=10000),11)
  value=await asyncio.wait_for(page.evaluate("localStorage.getItem('device_fingerprint')"),3)
  if isinstance(value,str):
   try:
    parsed=json.loads(value)
    if isinstance(parsed,str):value=parsed
    elif isinstance(parsed,dict):
     value=parsed.get('visitorId') or parsed.get('value') or parsed.get('data')
     if isinstance(value,dict):value=value.get('visitorId')
   except ValueError:pass
  if isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_-]{8,128}',value):
   result={'state':'ok','visitor_id':value}
 except Exception as error:result={'state':'unavailable','error_type':type(error).__name__}
 p=Path('/opt/ngzy-plus-debug/visitor-read3-current.json');p.write_text(json.dumps(result));p.chmod(0o600)
 tm['fail_reason']='仅只读获取visitorId，未提交领取'
 return False,tm['fail_reason']
