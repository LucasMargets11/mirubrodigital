import sys
from qa_lib import *
from privacy import act
sa = Admin('superadmin')
for rid in sys.argv[1:]:
    code, body = act(sa, rid, 'close', outcome='rejected', reason='duplicate')
    print(rid[:8], code, body.get('request', {}).get('status') or body.get('code'))
