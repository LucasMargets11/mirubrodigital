"""Aislamiento de red del entorno QA: sin salida real; Meta/OpenAI → simulador."""
import socket, requests
out = {}
for host in ('example.com', 'www.google.com'):
    try:
        socket.create_connection((host, 443), timeout=4).close(); out[host] = 'ALCANZABLE (MAL)'
    except OSError as e:
        out[host] = f'sin salida ({type(e).__name__})'
for host in ('graph.facebook.com', 'api.openai.com', 'recepcionista.qa.test', 'api.qa.test'):
    out[host + ' ip'] = socket.gethostbyname(host)
r = requests.get('https://graph.facebook.com/v23.0/debug_token', params={'input_token': 'x'}, timeout=5)
out['graph via CA de prueba'] = (r.status_code, r.headers.get('server'))
r = requests.get('https://recepcionista.qa.test/health', timeout=5)
out['bot /health'] = r.status_code
r = requests.get('https://api.qa.test/api/v1/health/', timeout=5)
out['mr /health'] = r.status_code
for k, v in out.items(): print(f'{k}: {v}')
