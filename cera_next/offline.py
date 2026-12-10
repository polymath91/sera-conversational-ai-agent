import json
from .security import redact,contains_secret
COMMANDS={'stats':('system_stats',None),'windows':('list_windows',None),'read':('read_file','path'),'ls':('list_directory','path'),'memory':('memory_recall','query'),'knowledge':('knowledge_search','query')}
HELP='Local commands: /local stats, /local windows, /local read PATH, /local ls PATH, /local memory QUERY, /local knowledge QUERY. Commands remain subject to permissions and Emergency Stop.'
def parse_command(text):
    text=text.strip()
    if text.casefold()!='/local' and not text.casefold().startswith('/local '): return None
    parts=text.split(None,2)
    if len(parts)<2 or parts[1].casefold() not in COMMANDS: raise ValueError(HELP)
    name,arg=COMMANDS[parts[1].casefold()]
    value=parts[2].strip().strip(chr(34)) if len(parts)>2 else str()
    if bool(arg)!=bool(value) or len(value)>2000 or contains_secret(value): raise ValueError(HELP)
    args={arg:value} if arg else {}
    if name=='read_file': args['max_chars']=4000
    return name,args
async def execute_local(executor,name,args,token=None):
    result=await executor.execute_async(name,args,token=token)
    if result.status=='approval_required':
        executor.approve_pending(result.exec_id,False)
        return 'This command requires approval and was not executed. Use the normal approval-enabled workflow.'
    return redact(json.dumps(result.to_dict(),ensure_ascii=False,default=str))[:6000]
