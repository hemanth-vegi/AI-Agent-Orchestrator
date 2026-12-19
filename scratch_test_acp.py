import subprocess
import json
import os
import pathlib

env_dict = {}
env_file = pathlib.Path('C:/Users/heman/AI-Agent-Orchestrator/.env')
if env_file.exists():
    for line in env_file.read_text(encoding='utf-8').splitlines():
        if '=' in line and not line.strip().startswith('#'):
            k, v = line.split('=', 1)
            env_dict[k.strip()] = v.strip()

test_env = os.environ.copy()
test_env.update(env_dict)

groq_key = env_dict.get('GROQ_API_KEY', '')
test_env['CLINE_PROVIDER'] = 'groq'
test_env['CLINE_API_KEY'] = groq_key
test_env['CLINE_MODEL'] = 'llama-3.3-70b-versatile'

cmd = ['node', r'C:\Users\heman\AppData\Roaming\npm\node_modules\cline\bin\cline', '--auto-approve', 'false', '--acp']
p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=test_env)

def send(obj):
    raw = json.dumps(obj)
    p.stdin.write(raw + '\n')
    p.stdin.flush()

send({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': 1, 'clientInfo': {'name': 'test', 'version': '1.0'}}})
init_line = p.stdout.readline().strip()
print('INIT RESP:', init_line[:200])

send({'jsonrpc': '2.0', 'id': 2, 'method': 'session/new', 'params': {'cwd': 'C:\\Users\\heman\\AI-Agent-Workspace', 'mcpServers': []}})
sess_line = p.stdout.readline().strip()
print('SESS RESP:', sess_line[:200])
sess_id = json.loads(sess_line)['result']['sessionId']

send({'jsonrpc': '2.0', 'id': 3, 'method': 'session/set_config_option', 'params': {'sessionId': sess_id, 'configId': 'model', 'value': 'llama-3.3-70b-versatile'}})
set_cfg_resp = p.stdout.readline().strip()
print('SET CFG RESP:', set_cfg_resp[:200])

send({'jsonrpc': '2.0', 'id': 4, 'method': 'session/prompt', 'params': {'sessionId': sess_id, 'prompt': [{'type': 'text', 'text': 'Reply with: HELLO_GROQ_TEST_WORKS'}]}})

for i in range(25):
    line = p.stdout.readline()
    if not line:
        break
    print(f'LINE {i}:', line.strip()[:200])
    try:
        data = json.loads(line)
        if data.get('id') == 4:
            print("Received response to id 4! Stopping.")
            break
    except Exception:
        pass

p.kill()
err = p.stderr.read()
if err:
    print("STDERR:", err)
