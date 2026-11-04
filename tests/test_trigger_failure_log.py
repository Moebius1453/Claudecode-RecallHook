""
import pathlib
import sys
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/'src'))
import gen_triggers
from memlib import llm

class Client:
    def __init__(self, reply): self.reply=reply
    def chat_json_reply(self,*args,**kwargs): return self.reply

for reply in (llm.JsonReply('malformed',None,'token=SYNTHETIC_SECRET'),
              llm.JsonReply('empty',None,''), llm.JsonReply('ok',['bad'],''),
              llm.JsonReply('ok',{'triggers':'bad'},'')):
    logs=[]
    with patch.object(gen_triggers.store,'list_files',return_value=[{'id':1,'path':'synthetic.md','description':'合成','name':'synthetic'}]), \
         patch.object(gen_triggers.store,'retired_keywords',return_value=set()), \
         patch.object(gen_triggers.store,'get_meta',return_value='0.6'), \
         patch.object(gen_triggers.store,'list_trigger_rows',return_value=[]), \
         patch.object(gen_triggers.cohesion.UtteranceIndex,'load',return_value=None):
        stats=gen_triggers.run(None,{},Client(reply),log=logs.append)
        assert stats['failed']==1 and stats['accepted']==0
        assert all('SYNTHETIC_SECRET' not in text for text in logs)
print('PASS 失败字段类型、空回复及失败日志无正文')
